#!/usr/bin/env python3
"""Release bot for the OnDemand apps in this repo.

Runs daily from a systemd user timer on a maintainer workstation (README.md).
For each app plugin it checks whether upstream published a version the app
does not offer yet. For each new version it:

  1. builds the image from the app's .def and uploads it to
     /ijc/PUBLIC/DATA/images (never overwriting a file);
  2. adds the version to the app on a branch off master (form defaults are
     never changed) and pushes it;
  3. publishes the branch to the ood-poc portal and checks that the portal
     serves it;
  4. renders the job script exactly as ood-poc serves it (cluster and
     partition rewritten for the POC cluster) and runs it as a Slurm job on
     the POC cluster, probing the running app;
  5. if that passes, opens a pull request to master and emails the
     maintainer, who reviews and merges. Merging publishes to production.

Any failure is emailed with the log; nothing reaches production without a
merge.

  release_bot.py [--dry-run] [--only APP]
  release_bot.py --test-existing APP:VERSION [--ref BRANCH]
      run steps 3-4 for a version the app already offers on BRANCH (default
      master): checks the POC path end to end, changes nothing else.
"""
import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time
import traceback
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONF = Path.home() / ".config/ood-release-bot/env"
STATE = Path.home() / ".cache/ood-release-bot"
REPO_SLUG = "carrerasresearch/onDemand"
IMAGES = "/ijc/PUBLIC/DATA/images"
RUN_ID = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
LOG = STATE / "logs" / f"{RUN_ID}.log"

cfg = {
    "SSH_HOST": "minastirith",           # cluster login: uploads, mail
    "POC_HOST": "hpclogin-new",          # POC cluster login, reached via SSH_HOST
    "POC_PARTITION": "hpc-new",
    "POC_SLURM_BIN": "/opt/slurm/20.11.9/bin",
    "KUBE_HOST": "super@maverick",       # kubectl for the ood-poc namespace
    "POC_DEPLOY_REPO": "carrerasresearch/OnDemandDocker",
    "POC_DEPLOY_REF": "poc-new-cluster",
}


# --------------------------------------------------------------------------- helpers
def log(msg):
    line = f"[{dt.datetime.now():%F %T}] {msg}"
    print(line, flush=True)
    with LOG.open("a") as f:
        f.write(line + "\n")


def run(cmd, *, cwd=None, check=True, input=None, timeout=None):
    """Run a command (list or shell string); return stdout. Logs stderr on failure."""
    shell = isinstance(cmd, str)
    p = subprocess.run(cmd, shell=shell, cwd=cwd, input=input, text=True, capture_output=True, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError(f"command failed ({p.returncode}): {cmd if shell else shlex.join(cmd)}\n{p.stdout[-2000:]}{p.stderr[-2000:]}")
    return p.stdout


BANNER = re.compile(r"^(Identity added|Initializing new SSH agent)")


def cluster(cmd, **kw):
    """Run a shell command on the cluster login host."""
    out = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", cfg["SSH_HOST"], cmd], **kw)
    return "\n".join(l for l in out.splitlines() if not BANNER.match(l))


def poc(cmd, **kw):
    """Run a shell command on the POC cluster login host (via SSH_HOST)."""
    return cluster(f"ssh -o BatchMode=yes -o ConnectTimeout=20 {cfg['POC_HOST']} {shlex.quote(cmd)}", **kw)


# Where tests run: the ood-poc portal and the POC cluster (default, used by
# every release), or production (--target production: the production portal's
# files, jobs on SSH_HOST; --gpu: Jupyter on the GPU partition).
TARGET = {"name": "ood-poc", "ns": "ood-poc", "gpu": False}


def kube_poc(cmd):
    return run(["ssh", "-o", "BatchMode=yes", cfg["KUBE_HOST"], f"kubectl -n {TARGET['ns']} {cmd}"])


def send_mail(to, subject, text):
    cluster(f"mail -s {shlex.quote('[OOD] ' + subject)} {shlex.quote(to)}", input=text)


def notify(subject, body):
    log(f"notify: {subject}")
    send_mail(cfg["NOTIFY_EMAIL"], subject, f"{body}\n\n-- \nrelease_bot.py on {os.uname().nodename}, log: {LOG}\n")


def http_json(url):
    return json.load(urllib.request.urlopen(url, timeout=30))


def render_erb(app_dir, template_text, context):
    """Render a batch-connect template like OOD does (form values as context.<attr>)."""
    ruby = ("require 'erb'; require 'json'; require 'ostruct'; "
            "context = OpenStruct.new(JSON.parse(ARGV[0])); "
            "print ERB.new(STDIN.read, trim_mode: '-').result(binding)")
    return run(["docker", "run", "--rm", "-i", "-v", f"{app_dir}:/app:ro", "-w", "/app", "ruby:3-slim",
                "ruby", "-e", ruby, json.dumps(context)], input=template_text)


def upload(local, name):
    """Copy an image to IMAGES atomically; refuse to overwrite."""
    dest = f"{IMAGES}/{name}"
    if "EXISTS" in cluster(f"test -e {dest} && echo EXISTS || true"):
        raise RuntimeError(f"{dest} already exists; not overwriting it")
    total = run(["sha256sum", str(local)]).split()[0]
    run(["scp", "-q", str(local), f"{cfg['SSH_HOST']}:{IMAGES}/.{name}.part"])
    remote = cluster(f"sha256sum {IMAGES}/.{name}.part").split()[0]
    if remote != total:
        raise RuntimeError(f"checksum mismatch after upload: {total} vs {remote}")
    # The login node refuses to exec mv; python's rename works on the CIFS share.
    cluster(f"python3 -c 'import os; os.rename(\"{IMAGES}/.{name}.part\", \"{dest}\")'")
    log(f"uploaded {dest} (sha256 {total})")
    return total


NEED_GB = {"jupyter": 45, "rstudio_bioconductor_321": 12, "vscode_cli_tunnel": 6}


def check_disk(app):
    free = os.statvfs(STATE).f_bavail * os.statvfs(STATE).f_frsize / 1e9
    if free < NEED_GB.get(app, 10):
        raise RuntimeError(f"only {free:.0f} GB free in {STATE}; building {app} needs about "
                           f"{NEED_GB.get(app, 10)} GB. Manual step: free disk space, then re-run.")


def userns_wrapper():
    """Prefix that lets `apptainer build --fakeroot` work from the systemd timer.

    Ubuntu's AppArmor only lets a program make an unprivileged user namespace
    with capabilities if a profile allows it. apptainer ships one for its
    starter, but for a user without /etc/subuid ranges the build makes its
    root-mapped namespace from the apptainer command itself, which has none,
    and %post dies at once with "Could not write info to setgroups: Permission
    denied". It works from a terminal in desktop VS Code only because VS Code's
    profile allows it and child processes inherit that. So when this process
    has no profile, run the build under apptainer's.
    """
    try:
        restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip() == "1"
        label = Path("/proc/self/attr/current").read_text().strip("\x00\n ")
    except OSError:
        return []
    if restricted and label == "unconfined" and Path("/etc/apparmor.d/apptainer").exists():
        return ["aa-exec", "-p", "apptainer", "--"]
    return []


def apptainer_build(sif, deffile, args, cwd):
    # Keep apptainer's scratch and cache with the bot's state, not in /tmp
    # (the host's /tmp is also what %post sees during a build).
    env = {**os.environ, "APPTAINER_TMPDIR": str(STATE / "build/tmp"), "APPTAINER_CACHEDIR": str(STATE / "build/cache")}
    (STATE / "build/tmp").mkdir(parents=True, exist_ok=True)
    cmd = userns_wrapper() + ["apptainer", "build", "--force", "--fakeroot"]
    for k, v in args.items():
        cmd += ["--build-arg", f"{k}={v}"]
    log(f"building {sif.name} ({', '.join(f'{k}={v}' for k, v in args.items())})")
    with (STATE / "logs" / f"{RUN_ID}-build-{sif.stem}.log").open("w") as f:
        try:
            p = subprocess.run(cmd + [str(sif), str(deffile)], cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT,
                               timeout=2 * 3600)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"apptainer build of {sif.name} took more than 2 h (stuck download?), see {f.name}")
    subprocess.run(["rm", "-rf", str(STATE / "build/cache")])
    if p.returncode:
        raise RuntimeError(f"apptainer build failed, see {f.name}")
    return dict(l.split("=", 1) for l in run(["apptainer", "exec", str(sif), "cat", "/etc/ood-image-versions"]).split())


# --------------------------------------------------------------------------- repo + POC
REPO = STATE / "repo"


def checkout(ref):
    if not (REPO / ".git").exists():
        run(["git", "clone", "-q", f"git@github.com:{REPO_SLUG}.git", str(REPO)])
    run(["git", "fetch", "-q", "origin"], cwd=REPO)
    run(["git", "checkout", "-q", "-B", "bot-work", f"origin/{ref}"], cwd=REPO)
    run(["git", "clean", "-qfdx"], cwd=REPO)
    return run(["git", "rev-parse", "HEAD"], cwd=REPO).strip()


def remote_branch_exists(branch):
    return bool(run(["git", "ls-remote", "--heads", "origin", branch], cwd=REPO).strip())


def publish_to_poc(ref):
    """Publish an onDemand ref on ood-poc and wait for the deploy workflow."""
    repo, wf = cfg["POC_DEPLOY_REPO"], "deploy-ood-poc.yml"
    started = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)
    run(["gh", "workflow", "run", wf, "-R", repo, "--ref", cfg["POC_DEPLOY_REF"], "-f", f"apps_ref={ref}"])
    run_id = None
    for _ in range(30):
        time.sleep(10)
        runs = json.loads(run(["gh", "run", "list", "-R", repo, "--workflow", wf, "-L", "5",
                               "--json", "databaseId,createdAt,event"]))
        new = [r for r in runs if r["event"] == "workflow_dispatch"
               and dt.datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00")) >= started]
        if new:
            run_id = new[0]["databaseId"]
            break
    if not run_id:
        raise RuntimeError("ood-poc deploy run did not start")
    log(f"ood-poc deploy run {run_id}")
    # The shared runner can be busy for a long time (Odoo deploys).
    run(["gh", "run", "watch", str(run_id), "-R", repo, "--exit-status", "-i", "30"], timeout=4 * 3600)


def poc_file(app, rel):
    """A file as the ood-poc portal serves it."""
    return kube_poc(f"exec deploy/ood-portal -c ood-container -- cat /var/www/ood/apps/sys/{app}/{rel}")


def poc_job(name, files, sbatch, timeout_min=30, extra=""):
    """Run a test job on the target cluster with the given files; return its output."""
    d = f"ood_release_bot_{name}_{RUN_ID}"
    local = STATE / "jobs" / d
    local.mkdir(parents=True)
    for rel, content in {**files, "test.sbatch": sbatch}.items():
        p = local / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, Path):
            p.write_bytes(content.read_bytes())
            p.chmod(content.stat().st_mode)
        else:
            p.write_text(content)
    # Homes are shared between the login hosts; tar cannot run on SSH_HOST.
    cluster(f"mkdir -p {d}")
    run(f"scp -qr {shlex.quote(str(local))}/. {cfg['SSH_HOST']}:{d}/")
    if TARGET["name"] == "production":
        on, sb, part = cluster, "", TARGET["partition"]
    else:
        on, sb, part = poc, cfg["POC_SLURM_BIN"] + "/", cfg["POC_PARTITION"]
    job = on(f"cd {d} && {sb}sbatch --parsable -p {part} {extra} -J ood_release_bot_{name} -t {timeout_min} -o test.out test.sbatch").strip().splitlines()[-1]
    log(f"{TARGET['name']} job {job} ({name}, partition {part})")
    for _ in range(timeout_min * 4 + 60):
        if not on(f"{sb}squeue -h -j {job} 2>/dev/null || true").strip():
            break
        time.sleep(15)
    out = cluster(f"cat {d}/test.out 2>/dev/null || true")
    if os.environ.get("RELEASE_BOT_KEEP_JOBS"):
        log(f"keeping ~/{d} on the cluster (RELEASE_BOT_KEEP_JOBS)")
    else:
        cluster(f"rm -rf {d}", check=False)
    log(f"POC job output:\n{out}")
    return job, out


def slurm_check(app, image):
    """Files and job lines that run ood_slurm.sh's self-test in IMAGE: the
    cluster's Slurm commands inside the app's container (ood-poc's copy)."""
    try:
        helper = poc_file(app, "template/ood_slurm.sh")
    except RuntimeError:
        return {}, 'echo "ood-slurm: not in this ref"\n'
    return {"ood_slurm.sh": helper}, f"""module load singularity >/dev/null 2>&1
# An empty user config: singularity warns about ~/.singularity/remote.yaml when
# the home keeps it at mode 700 (the Isilon homes do), and the self-test reads
# that warning as the start of its result.
( export SINGULARITY_CONFIGDIR="$PWD/singularity-config"; mkdir -p "$SINGULARITY_CONFIGDIR"
  source ./ood_slurm.sh; ood_slurm_setup "{image}" "$PWD/slurmcheck" >/dev/null; ood_slurm_selftest "{image}" ) 2>&1 | tail -1
"""


SLURM_OK = re.compile(r"^ood-slurm: (ok|disabled|not in this ref)", re.M)


SBATCH_HEAD = """#!/bin/bash
#SBATCH -c 2
#SBATCH --mem=8G
# Through the home path: Slurm gives the physical one (/ijc/... behind a home
# link), which the containers don't see; they mount the home.
cd "$HOME/${SLURM_SUBMIT_DIR##*/}" 2>/dev/null || cd "$SLURM_SUBMIT_DIR"
echo "node=$(hostname)"
# OOD's job environment provides the module function to the app scripts.
source /etc/profile.d/lmod.sh; [[ $(type -t module) == "function" ]] && export -f module
export port=$(python3 -c 'import socket;s=socket.socket();s.bind(("",0));print(s.getsockname()[1])')
"""


# --------------------------------------------------------------------------- plugins
class Release:
    """One new version. The form value is the description itself (label ==
    key), because OOD's session card shows the value; `short` (e.g. "3.24",
    "2026.11") names the image file, the branch and the test job."""
    def __init__(self, short, label, image, deffile, build_args, summary):
        self.short, self.label, self.image, self.deffile = short, label, image, deffile
        self.build_args, self.summary = build_args, summary

    @property
    def key(self):
        return self.label


def slug(text):
    return re.sub(r"[^A-Za-z0-9.]+", "-", text).strip("-")[:60]


def offered_keys(app):
    """Descriptive keys of the images table in an app's script.sh.erb."""
    return re.findall(r'^    "([^"]+)" =>', (REPO / app / "template/script.sh.erb").read_text(), re.M)


def resolve_key(app, text):
    """Map a short name ("3.23", "2026.11", "1.144.0", "ehmm") to a key."""
    script = (REPO / app / "template/script.sh.erb").read_text()
    keys = offered_keys(app)
    if text in keys:
        return text
    m = re.search(rf'"{re.escape(text)}" => "([^"]+)"', script)     # an old short name (aliases)
    if m and m.group(1) in keys:
        return m.group(1)
    rows = dict(re.findall(r'^    "([^"]+)" => (.*)$', script, re.M))   # key -> image path(s)
    hits = [k for k in keys if text.lower() in k.lower() or text in rows.get(k, "")]
    if len(hits) != 1:
        raise RuntimeError(f"{text!r} matches {len(hits)} versions of {app}: {keys}")
    return hits[0]


def insert_after(text, anchor_re, line, what):
    new, n = re.subn(anchor_re, lambda m: m.group(0) + line, text, count=1)
    if n != 1:
        raise RuntimeError(f"could not find {what}")
    return new


class RStudio:
    app = "rstudio_bioconductor_321"
    title = "RStudio"

    def offered(self):
        return [m.group(1) for k in offered_keys(self.app) if (m := re.match(r"Bioconductor (\d+\.\d+),", k))]

    def detect(self):
        best, url = None, "https://hub.docker.com/v2/repositories/bioconductor/tidyverse/tags?page_size=100"
        while url:
            d = http_json(url)
            for t in d["results"]:
                m = re.fullmatch(r"(\d+)\.(\d+)-R-(\d+)\.(\d+)\.(\d+)", t["name"])
                if m and (best is None or tuple(map(int, m.groups())) > best[0]):
                    best = (tuple(map(int, m.groups())), t["name"])
            url = d.get("next")
        bioc, tag = f"{best[0][0]}.{best[0][1]}", best[1]
        log(f"[{self.app}] offers {self.offered()}; latest bioconductor/tidyverse: {tag}")
        if bioc in self.offered():
            return []
        rstudio = latest_rstudio()
        r = tag.split("-R-")[1]
        return [Release(bioc, f"Bioconductor {bioc}, R {r}, RStudio {'.'.join(rstudio.split('.')[:2])}",
                        f"bioconductor_{bioc}.sif", "rstudio_bioconductor.def",
                        {"BIOC_TAG": tag, "RSTUDIO_VERSION": rstudio},
                        f"Bioconductor {bioc} (R {r}, RStudio Server {rstudio})")]

    def patch(self, rel):
        d = REPO / self.app
        f = d / "form.yml"
        f.write_text(insert_after(f.read_text(), r"  bioc_version:\n(?:    .*\n)*?    options:\n",
                                  f'      - ["{rel.label}", "{rel.label}"]\n', "bioc_version options in form.yml"))
        f = d / "template/script.sh.erb"
        f.write_text(insert_after(f.read_text(), r"  images = \{\n",
                                  f'    "{rel.key}" => ["{IMAGES}/{rel.image}", "rstudio_server_bioconductor_{rel.short}"],\n',
                                  "images table in script.sh.erb"))

    def poc_test(self, key):
        script = render_erb(REPO / self.app, poc_file(self.app, "template/script.sh.erb"), {"bioc_version": key})
        if f'echo "Version {key}:' not in script:
            raise RuntimeError(f"ood-poc's script.sh.erb does not offer {key}")
        workdir = re.search(r'^workdir="\$\{HOME\}/([^"]+)"$', script, re.M).group(1)
        image = re.search(r'export RSTUDIO_SERVER_IMAGE="([^"]+)"', script).group(1)
        sfiles, sline = slurm_check(self.app, image)
        sbatch = SBATCH_HEAD + sline + """bash ./script.sh > rserver.log 2>&1 &
pid=$!
python3 ./probe.py "$port" "$USER"
kill $pid; pkill -u "$USER" -f "rserver --www-port $port"; wait
"""
        job, out = poc_job(f"rstudio_{slug(key)}", {"script.sh": script, "probe.py": HERE / "probes/rstudio.py",
                                               "bin/auth": REPO / self.app / "template/bin/auth", **sfiles}, sbatch)
        ok = (SLURM_OK.search(out) and "sign_in: 200" in out and re.search(r"^ide: 200 .*title: RStudio", out, re.M)
              and re.search(rf"^rsession: .*--r-libs-user \S*/{re.escape(workdir)}/R/user-libs", out, re.M))
        return bool(ok), job, out


class Jupyter:
    app = "jupyter"
    title = "Jupyter Lab"

    # Cell Ranger releases come from 10x's signed links, so they are not
    # downloaded here: a maintainer puts cellranger-X.Y.Z.tar.gz (and
    # cellranger-arc-X.Y.Z.tar.gz) in IMAGES, and the next image uses the newest.
    CR_FILE = re.compile(r"^cellranger-(\d+\.\d+\.\d+)\.tar(?:\.gz)?$")
    ARC_FILE = re.compile(r"^cellranger-arc-(\d+\.\d+\.\d+)\.tar(?:\.gz)?$")
    # Image with Cell Ranger 9.0.1 / ARC 2.0.2 in /opt, used to re-create those
    # tarballs when the copies in IMAGES are damaged.
    CELLRANGER_FALLBACK_IMAGE = "jupyter-cellranger-gpu-cuda-13.sif"

    def offered(self):
        """(jupyterlab, torch, cellranger) major.minor of each offered image.

        Labels without "Cell Ranger X.Y" are the cuda11/cuda13 images (9.0).
        """
        form = (REPO / self.app / "form.yml").read_text()
        out = []
        for label in re.findall(r'^ +- \["([^"]*JupyterLab [^"]*)"', form, re.M):
            jl = re.search(r"JupyterLab (\d+)\.(\d+)", label)
            t = re.search(r"PyTorch (\d+)\.(\d+)", label)
            cr = re.search(r"Cell Ranger (\d+)\.(\d+)", label)
            if jl and t:
                out.append((tuple(map(int, jl.groups())), tuple(map(int, t.groups())),
                            tuple(map(int, cr.groups())) if cr else (9, 0)))
        return out

    def cellranger_files(self):
        """{"cellranger": (version, file), "arc": (version, file)}: newest in IMAGES."""
        names = cluster(f"ls -1 {IMAGES}").split()
        newest = {}
        for kind, rx in (("cellranger", self.CR_FILE), ("arc", self.ARC_FILE)):
            found = [(tuple(map(int, m.group(1).split("."))), m.group(1), n) for n in names if (m := rx.match(n))]
            if not found:
                raise RuntimeError(f"no {kind} tarball in {IMAGES}")
            _, v, n = max(found)
            newest[kind] = (v, n)
        return newest

    # A new image is a new entry in the users' Image select and about 7 GB, so
    # make one about twice a year, from releases that have settled: once the
    # newest image is MAX_AGE_DAYS old, take the newest patch of the newest
    # JupyterLab minor that came out MINOR_SETTLED_DAYS ago (JupyterLab keeps
    # patching its current minor, so "last patch is old" would fall back to an
    # older minor), and the newest torchvision (with its torch) that is
    # SETTLED_DAYS old. A newer Cell Ranger, which a maintainer puts in IMAGES
    # on purpose, does not wait.
    MINOR_SETTLED_DAYS = 30
    SETTLED_DAYS = 14
    MAX_AGE_DAYS = 180
    # The release that adds an image also replaces images nobody started in
    # the last UNUSED_DAYS (from the image each session records in its Slurm
    # job comment, submit.yml.erb), when an image with the same Python takes
    # their place: their sessions and modules then open the new image.
    UNUSED_DAYS = 90
    JOB_NAME = "ood_jupyter"
    COMMENT = "ood_image="

    def detect(self):
        today = dt.date.today()
        jl = self.settled_jupyterlab(today)
        torch, tv = self.torch_pair(today)
        cr = self.cellranger_files()
        cr_v, arc_v = cr["cellranger"][0], cr["arc"][0]
        mm = lambda v: tuple(map(int, v.split(".")[:2]))
        want = (mm(jl), mm(torch), mm(cr_v))
        have = self.offered()
        newest = self.newest_image_month()
        age = (today - newest).days if newest else None
        log(f"[{self.app}] offers (jupyterlab, torch, cellranger) "
            f"{[tuple('.'.join(map(str, x)) for x in h) for h in have]}, newest image from {newest:%Y-%m} "
            f"({age} days); settled: jupyterlab {jl}, torch {torch} "
            f"(torchvision {tv}); Cell Ranger {cr_v}, ARC {arc_v} (from {IMAGES})" if newest else
            f"[{self.app}] offers {have}; settled: jupyterlab {jl}, torch {torch} (torchvision {tv}); Cell Ranger {cr_v}")
        if any(all(h[i] >= want[i] for i in range(3)) for h in have):
            return []
        new_cellranger = all(h[2] < want[2] for h in have)
        if age is not None and age < self.MAX_AGE_DAYS and not new_cellranger:
            log(f"[{self.app}] newer releases exist; next image once the newest is {self.MAX_AGE_DAYS} days old")
            return []
        short = today.strftime("%Y.%m")     # names the image file
        script = (REPO / self.app / "template/script.sh.erb").read_text()
        while f"jupyter-cellranger_{short}.sif" in script:
            short += ".1"
        # The CUDA version PyTorch was built for is filled in after the build.
        label = (f"Python 3.12, JupyterLab {'.'.join(map(str, want[0]))}, "
                 f"PyTorch {'.'.join(map(str, want[1]))} (CUDA ?), Cell Ranger {'.'.join(map(str, want[2]))}")
        rel = Release(short, label, f"jupyter-cellranger_{short}.sif", "jupyter-cellranger.def",
                      {"JUPYTERLAB_VERSION": jl, "TORCH_VERSION": torch, "TORCHVISION_VERSION": tv,
                       "CELLRANGER_VERSION": cr_v, "CELLRANGER_ARC_VERSION": arc_v},
                      f"image {short}: JupyterLab {jl}, PyTorch {torch}, Cell Ranger {cr_v} (ARC {arc_v}), Python 3.12")
        rel.retire, rel.notes = self.unused_images("3.12", today)
        return [rel]

    # ---- release timing
    @staticmethod
    def pypi_dates(package):
        """{version: date of its first upload} for a package's stable releases on PyPI."""
        rels = http_json(f"https://pypi.org/pypi/{package}/json")["releases"]
        return {v: dt.date.fromisoformat(min(f["upload_time"] for f in files)[:10])
                for v, files in rels.items() if files and re.fullmatch(r"\d+(\.\d+)+", v)
                and not all(f.get("yanked") for f in files)}

    def settled_jupyterlab(self, today):
        """Newest patch of the newest JupyterLab minor whose x.y.0 is MINOR_SETTLED_DAYS old."""
        dates = self.pypi_dates("jupyterlab")
        num = lambda v: tuple(int(x) for x in v.split("."))
        minors = {}
        for v in dates:
            minors.setdefault(num(v)[:2], []).append(v)
        settled = [max(vs, key=num) for vs in minors.values()
                   if (today - min(dates[v] for v in vs)).days >= self.MINOR_SETTLED_DAYS]
        return max(settled, key=num)

    def newest_image_month(self):
        """First day of the month of the newest dated image offered (jupyter-cellranger_YYYY.MM*.sif)."""
        script = (REPO / self.app / "template/script.sh.erb").read_text()
        months = [dt.date(int(y), int(m), 1) for y, m in re.findall(r"jupyter-cellranger_(\d{4})\.(\d{2})[.\d]*\.sif", script)]
        return max(months, default=None)

    def torch_pair(self, today):
        """Newest settled torchvision and the PyTorch it was released for.

        torchvision follows torch by days or weeks, so a brand-new torch is
        used only once its torchvision exists. torchvision used to require
        its torch exactly ("torch==2.14.0"); since 0.29.1 it gives only a
        lower bound ("torch>=2.14.0"), and 0.29.2 came out with torch 2.15.0.
        So with a lower bound, take the newest torch minor (at or above it)
        whose first release came out no later than the torchvision release.
        The Jupyter test checks the pair (torchvision's compiled nms on CPU).
        """
        num = lambda v: [int(x) for x in v.split(".")]
        tv_dates = self.pypi_dates("torchvision")
        tv = max((v for v, d in tv_dates.items() if (today - d).days >= self.SETTLED_DAYS), key=num)
        req = http_json(f"https://pypi.org/pypi/torchvision/{tv}/json")["info"]["requires_dist"] or []
        m = next((re.search(r"torch\s*(==|>=)\s*(\d+)\.(\d+)", r) for r in req if r.startswith("torch")), None)
        if not m:
            raise RuntimeError(f"torchvision {tv} has no torch requirement: {req}")
        low = [int(m.group(2)), int(m.group(3))]
        torch_dates = self.pypi_dates("torch")
        if m.group(1) == "==":
            minor = low
        else:
            started = {}   # minor -> date of its first release
            for v, d in torch_dates.items():
                k = tuple(num(v)[:2])
                started[k] = min(d, started.get(k, d))
            minor = list(max(k for k, d in started.items() if list(k) >= low and d <= tv_dates[tv]))
        same_minor = sorted((v for v in torch_dates if num(v)[:2] == minor), key=num)
        if not same_minor:
            raise RuntimeError(f"no torch {minor[0]}.{minor[1]}.x release for torchvision {tv}")
        return same_minor[-1], tv

    # ---- replacing unused images
    def image_table(self):
        """[(label, image)] in table order, {alias: label} and the default label (script.sh.erb)."""
        text = (REPO / self.app / "template/script.sh.erb").read_text()
        rows = re.findall(r'^    "([^"]+)" => "([^"]+)",$', text, re.M)
        am = re.search(r"^  aliases = \{(.*)\}$", text, re.M)
        aliases = dict(re.findall(r'"([^"]+)" => "([^"]+)"', am.group(1))) if am else {}
        default = re.search(r'^  default = "([^"]+)"$', text, re.M).group(1)
        return rows, aliases, default

    def usage(self, since):
        """[(date, user, label)] of the app's sessions since a date that recorded their
        image, the value resolved to the images table like script.sh.erb does."""
        rows, aliases, default = self.image_table()
        labels = {l for l, _ in rows}
        out = cluster(f"sacct -a -X -n -P --name={self.JOB_NAME} -S {since:%Y-%m-%d} -E now -o start,user,comment")
        sessions = []
        for line in out.splitlines():
            start, user, comment = (line.split("|", 2) + ["", ""])[:3]
            if not comment.startswith(self.COMMENT) or not re.match(r"\d{4}-\d\d-\d\d", start):
                continue
            value = comment[len(self.COMMENT):]
            key = aliases.get(value, value)
            sessions.append((dt.date.fromisoformat(start[:10]), user, key if key in labels else default))
        return sessions

    def unused_images(self, python, today):
        """Images to replace with the new one, and lines on usage for the PR.

        Replaced: no session in UNUSED_DAYS, same Python as the new image (so
        users' pip packages carry over), and not the form default (the
        fallback for any unknown value). Only once the job comments cover the
        whole period."""
        since = today - dt.timedelta(days=self.UNUSED_DAYS)
        rows, _, default = self.image_table()
        try:
            sessions = self.usage(today - dt.timedelta(days=2 * self.UNUSED_DAYS))
        except Exception as e:
            log(f"[{self.app}] session usage not available: {e}")
            return [], [f"No image is replaced: the sessions' usage could not be read from Slurm ({str(e)[:200]})."]
        first = min((d for d, _, _ in sessions), default=None)
        recent = [(d, u, l) for d, u, l in sessions if d >= since]
        notes = [f"Sessions per image in the last {self.UNUSED_DAYS} days (from the image each session records "
                 f"in its Slurm job comment):"]
        for label, _ in rows:
            mine = [(d, u) for d, u, l in recent if l == label]
            notes.append(f"- {label}: " + (f"{len(mine)} sessions, {len({u for _, u in mine})} users, "
                                           f"last {max(d for d, _ in mine)}" if mine else "none"))
        if first is None or first > since:
            log(f"[{self.app}] sessions record their image only since {first}; no image is replaced yet")
            return [], notes + [f"No image is replaced yet: sessions record their image only since "
                                f"{first or 'today'}, less than {self.UNUSED_DAYS} days ago."]
        py = lambda l: (re.match(r"Python (\d+\.\d+)", l) or [None, None])[1]
        used = {l for _, _, l in recent}
        retire = [(label, image) for label, image in rows
                  if label not in used and label != default and py(label) == python]
        log(f"[{self.app}] unused for {self.UNUSED_DAYS} days, replaced by the new image: {[l for l, _ in retire]}")
        return retire, notes

    @staticmethod
    def label_after_build(rel, versions):
        rel.label = rel.label.replace("(CUDA ?)", f"(CUDA {versions.get('torch_cuda', '?')})")
        # The scverse stack is not pinned: name the versions the build got.
        if "scanpy" in versions and "liana" in versions:
            mm = lambda v: ".".join(v.split(".")[:2])
            rel.label += f", scanpy {mm(versions['scanpy'])}, LIANA+ {mm(versions['liana'])}"
            rel.summary += f", scanpy {versions['scanpy']}, LIANA+ {versions['liana']}"

    def build_context(self, rel):
        """Put cellranger.tar.gz and cellranger-arc.tar.gz in the build directory.

        Uses the tarballs in IMAGES when intact; a damaged one is re-created
        from the same release installed in CELLRANGER_FALLBACK_IMAGE (if it
        has it) and the maintainer is emailed to replace it.
        """
        d = STATE / "build" / "jupyter-ctx"
        d.mkdir(parents=True, exist_ok=True)
        intact = lambda p: subprocess.run(["gzip", "-t", str(p)], capture_output=True).returncode == 0
        files = self.cellranger_files()
        damaged = []
        for kind, fixed, opt_prefix in (("cellranger", "cellranger.tar.gz", "cellranger"),
                                        ("arc", "cellranger-arc.tar.gz", "cellranger-arc")):
            version, name = files[kind]
            cache = d / f"{opt_prefix}-{version}.tar.gz"       # per-version cache
            if not (cache.exists() and intact(cache)):
                run(["scp", "-q", f"{cfg['SSH_HOST']}:{IMAGES}/{name}", str(cache)])
            if not intact(cache):
                damaged.append(name)
                src = STATE / "build" / self.CELLRANGER_FALLBACK_IMAGE
                if not src.exists():
                    log(f"{IMAGES}/{name} is damaged; copying {src.name} to re-create it")
                    run(["scp", "-q", f"{cfg['SSH_HOST']}:{IMAGES}/{src.name}", str(src)])
                opt_dir = f"{opt_prefix}-{version}"
                log(f"re-creating {name} from /opt/{opt_dir} in {src.name}")
                with cache.open("wb") as out:
                    p = subprocess.run(["apptainer", "exec", str(src), "tar", "-C", "/opt", "-czf", "-", opt_dir],
                                       stdout=out)
                if p.returncode or not intact(cache):
                    cache.unlink(missing_ok=True)
                    raise RuntimeError(f"{IMAGES}/{name} is damaged and {src.name} has no /opt/{opt_dir}. "
                                       f"Manual step: download {name} again from 10x Genomics.")
            target = d / fixed
            target.unlink(missing_ok=True)
            os.link(cache, target)
        if damaged:
            notify("release bot: Cell Ranger archives in the images folder are damaged",
                   f"These files in {IMAGES} fail 'gzip -t' (truncated or corrupt):\n  " + "\n  ".join(damaged) +
                   f"\n\nThe build used copies re-created from the same release installed in "
                   f"{self.CELLRANGER_FALLBACK_IMAGE}, kept in {d}.\n\n"
                   f"Manual step: replace the files in {IMAGES} with fresh downloads from 10x Genomics "
                   f"(or with the re-created copies in {d}).")
        return d

    def patch(self, rel):
        d = REPO / self.app
        f = d / "form.yml"
        f.write_text(insert_after(f.read_text(), r"  jupyter_image:\n(?:    .*\n)*?    options:\n",
                                  f'      - ["{rel.label}", "{rel.label}"]\n', "jupyter_image options in form.yml"))
        f = d / "template/script.sh.erb"
        f.write_text(insert_after(f.read_text(), r"  images = \{\n", f'    "{rel.key}" => "{IMAGES}/{rel.image}",\n',
                                  "images table in script.sh.erb"))
        for label, image in getattr(rel, "retire", []):
            self.replace(label, image, rel.key)

    def replace(self, label, image, new):
        """Take an image out of the select; its label, its short names and its module
        version (the image file's version) now open the image `new`."""
        f = REPO / self.app / "form.yml"
        text, n = re.subn(rf'^ +- \["{re.escape(label)}", "{re.escape(label)}"\]\n', "", f.read_text(), flags=re.M)
        if n != 1:
            raise RuntimeError(f"form.yml: no option {label!r}")
        f.write_text(text)
        f = REPO / self.app / "template/script.sh.erb"
        text, n = re.subn(rf'^    "{re.escape(label)}" => "[^"]+",\n', "", f.read_text(), flags=re.M)
        if n != 1:
            raise RuntimeError(f"script.sh.erb: no image row {label!r}")
        m = re.search(r"^  aliases = \{(.*)\}$", text, re.M)
        pairs = re.findall(r'"([^"]+)" => "([^"]+)"', m.group(1))
        pairs = [(a, new if t == label else t) for a, t in pairs]
        v = re.search(r"_(\d+(?:\.\d+)+)\.sif$", image)
        for alias in [label] + ([v.group(1)] if v else []):
            if alias not in dict(pairs):
                pairs.append((alias, new))
        line = "  aliases = { " + ", ".join(f'"{a}" => "{t}"' for a, t in pairs) + " }"
        f.write_text(text[:m.start()] + line + text[m.end():])

    def check_replaced(self, rel):
        """The replaced images' labels and short names render to the new image (as ood-poc serves it)."""
        template = poc_file(self.app, "template/script.sh.erb")
        _, aliases, _ = self.image_table()
        wrong = []
        for value in sorted(a for a, t in aliases.items() if t == rel.key):
            script = render_erb(REPO / self.app, template, {"jupyter_image": value, "use_gpu": "No (CPU node)"})
            if f'export JUPYTERLAB_IMAGE="{IMAGES}/{rel.image}"' not in script:
                wrong.append(value)
        if wrong:
            raise RuntimeError(f"on ood-poc these saved values do not open {rel.image}: {wrong}")

    def poc_test(self, key):
        gpu = TARGET["gpu"]
        script = render_erb(REPO / self.app, poc_file(self.app, "template/script.sh.erb"),
                            {"jupyter_image": key, "use_gpu": "Yes (GPU)" if gpu else "No (CPU node)"})
        m = re.search(r'export JUPYTERLAB_IMAGE="([^"]+)"', script)
        if not m or f'echo "Image {key}:' not in script:
            raise RuntimeError(f"ood-poc's script.sh.erb does not offer {key}")
        sfiles, sline = slurm_check(self.app, m.group(1))
        sbatch = SBATCH_HEAD + sline + r"""host=$(hostname)
password=pw$RANDOM$RANDOM; SALT=s$RANDOM
export CONFIG_FILE="$PWD/config.py"
cat > "$CONFIG_FILE" <<EOL
c.ServerApp.ip = '*'
c.ServerApp.port = ${port}
c.ServerApp.port_retries = 0
c.ServerApp.token = u''
c.ServerApp.password = u'sha1:${SALT}:$(echo -n "${password}${SALT}" | sha1sum | awk '{print $1}')'
c.ServerApp.base_url = '/node/${host}/${port}/'
c.ServerApp.open_browser = False
c.ServerApp.disable_check_xsrf = True
EOL
module load singularity >/dev/null 2>&1
# Same environment as the app: --cleanenv and the conda env activated.
singularity exec --cleanenv "%s" bash --norc -c 'source /opt/conda/etc/profile.d/conda.sh && conda activate jlab-env && python -c "import zmq, jupyterlab, numpy, torch; print(\"imports: torch\", torch.__version__, \"cuda\", torch.version.cuda, \"jupyterlab\", jupyterlab.__version__)"'
# torchvision's compiled ops must match torch (the bot pairs them by release date).
singularity exec --cleanenv "%s" bash --norc -c 'source /opt/conda/etc/profile.d/conda.sh && conda activate jlab-env && python -c "import torch, torchvision; b = torch.tensor([[0., 0, 10, 10], [1, 1, 11, 11]]); print(\"torchvision: ok\", torchvision.__version__, \"nms\", torchvision.ops.nms(b, torch.tensor([0.9, 0.8]), 0.5).tolist())"' 2>&1 | tail -1 | sed '/^torchvision: ok/!s/^/torchvision: FAILED /'
if [ -n "$TEST_GPU" ]; then
singularity exec --nv --cleanenv "%s" bash --norc -c 'source /opt/conda/etc/profile.d/conda.sh && conda activate jlab-env && python -c "import zmq, torch, torchvision; ok = torch.cuda.is_available(); print(\"gpu:\", ok, torch.cuda.get_device_name(0) if ok else \"\"); x = torch.rand(2000, 2000, device=\"cuda\"); print(\"gpu_matmul:\", bool((x @ x).sum() > 0)); b = torch.tensor([[0., 0, 10, 10], [1, 1, 11, 11]], device=\"cuda\"); print(\"gpu_nms:\", torchvision.ops.nms(b, torch.tensor([0.9, 0.8], device=\"cuda\"), 0.5).tolist())"' 2>&1 | tail -4
fi
# scverse stack (images that have it): scanpy, decoupler and LIANA+ on synthetic data.
singularity exec --cleanenv "%s" bash --norc -c 'source /opt/conda/etc/profile.d/conda.sh && conda activate jlab-env && python ./scverse.py' 2>&1 | tail -40
# Stale packages in the user's pip folder must not override the image's (images with sitecustomize.py).
singularity exec --cleanenv "%s" bash --norc -c 'source /opt/conda/etc/profile.d/conda.sh && conda activate jlab-env && python ./usersite.py' 2>&1 | tail -5
singularity exec --cleanenv "%s" bash --norc -c 'export PATH=/opt/cellranger:/opt/cellranger-arc:/opt/cellranger-9.0.1:/opt/cellranger-arc-2.0.2:$PATH; cellranger --version; cellranger-arc --version' 2>&1 | sed 's/^/cellranger: /'
bash ./script.sh > jupyter.log 2>&1 &
pid=$!
python3 ./probe.py "$port" "$host" "$password"
pkill -u "$USER" -f "port=${port}"; kill $pid 2>/dev/null; wait
""" % ((m.group(1),) * 6)
        if gpu:
            sbatch = sbatch.replace('echo "node=$(hostname)"\n', 'export TEST_GPU=1\necho "node=$(hostname)"\n', 1)
        job, out = poc_job(f"jupyter_{slug(key)}", {"script.sh": script, "probe.py": HERE / "probes/jupyter.py",
                                                      "scverse.py": HERE / "probes/scverse.py",
                                                      "usersite.py": HERE / "probes/usersite.py", **sfiles}, sbatch,
                           extra="--gres=gpu:1" if gpu else "")
        ok = (SLURM_OK.search(out) and re.search(r"^imports: torch", out, re.M) and "login: 200" in out and "api_status: 200" in out
              and "lab: 200 True" in out and "kernel: idle" in out
              and re.search(r"^cellranger: cellranger (cellranger-)?\d+\.\d+\.\d+", out, re.M)
              and re.search(r"^cellranger: cellranger-arc (cellranger-arc-)?\d+\.\d+\.\d+", out, re.M))
        # Images labelled with LIANA+ must pass the scverse check; others skip it.
        ok = ok and (re.search(r"^scverse: ok", out, re.M) if "LIANA+" in key else "scverse: FAILED" not in out)
        ok = ok and re.search(r"^usersite: (ok|not protected)", out, re.M)
        ok = ok and not re.search(r"^torchvision: FAILED (?!ModuleNotFoundError)", out, re.M)
        if gpu:
            ok = ok and re.search(r"^gpu: True", out, re.M) and "gpu_matmul: True" in out and "gpu_nms: [0]" in out
        return bool(ok), job, out


class VSCode:
    app = "vscode_cli_tunnel"
    title = "VS Code Tunnel"

    def offered(self):
        return [m.group(1) for k in offered_keys(self.app) if (m := re.match(r"VS Code (\d+\.\d+\.\d+),", k))]

    # VS Code ships a minor release about every week, plus recovery patches.
    # The image only provides the tunnel CLI (the editor installs its own
    # matching server on connect), so update about once a quarter, to a minor
    # release that has settled.
    SETTLED_DAYS = 14   # newest patch of the chosen minor is at least this old
    MAX_AGE_DAYS = 90   # update only once the offered version is this old

    @staticmethod
    def release_dates():
        """{version: date} for VS Code stable releases (GitHub releases)."""
        dates, page = {}, 1
        while page <= 5:
            rels = http_json(f"https://api.github.com/repos/microsoft/vscode/releases?per_page=100&page={page}")
            if not rels:
                break
            for r in rels:
                if re.fullmatch(r"\d+\.\d+\.\d+", r["tag_name"]) and not r.get("prerelease"):
                    dates[r["tag_name"]] = dt.date.fromisoformat(r["published_at"][:10])
            page += 1
        return dates

    def detect(self):
        dates = self.release_dates()
        today = dt.date.today()
        num = lambda v: tuple(int(x) for x in v.split("."))
        minors = {}
        for v in dates:
            minors.setdefault(num(v)[:2], []).append(v)
        settled = [max(vs, key=num) for m, vs in minors.items()
                   if (today - max(dates[v] for v in vs)).days >= self.SETTLED_DAYS]
        target = max(settled, key=num)
        cur = max(self.offered(), key=num, default=None)
        cur_age = (today - dates[cur]).days if cur in dates else None
        log(f"[{self.app}] offers {self.offered()}, newest {cur}"
            f"{f' ({cur_age} days old)' if cur_age is not None else ''}; newest VS Code {max(dates, key=num)}, "
            f"newest settled (>= {self.SETTLED_DAYS} days) {target}")
        if cur and (num(cur) >= num(target) or (cur_age is not None and cur_age < self.MAX_AGE_DAYS)):
            return []
        return [Release(target, f"VS Code {target}, Slurm client 20.11", f"vscode-tunnel_{target}.sif",
                        "vscode-tunnel.def", {"VSCODE_VERSION": target}, f"VS Code {target}")]

    def patch(self, rel):
        d = REPO / self.app
        f = d / "form.yml.erb"
        f.write_text(insert_after(f.read_text(), r"  vscode_version:\n(?:    .*\n)*?    options:\n",
                                  f'      - ["{rel.label}", "{rel.label}"]\n', "vscode_version options in form.yml.erb"))
        f = d / "template/script.sh.erb"
        f.write_text(insert_after(f.read_text(), r"  images = \{\n", f'    "{rel.key}" => "{IMAGES}/{rel.image}",\n',
                                  "images table in script.sh.erb"))

    def poc_test(self, key):
        # The tunnel itself needs an interactive Microsoft login; test the image
        # the POC-served script points at: CLI version, tunnel CLI, Slurm client.
        script = render_erb(REPO / self.app, poc_file(self.app, "template/script.sh.erb"), {"vscode_version": key})
        if f'echo "Version {key}:' not in script:
            raise RuntimeError(f"ood-poc's script.sh.erb does not offer {key}")
        image = re.search(r'^SINGULARITY_IMAGE="([^"]+)"$', script, re.M).group(1)
        sfiles, sline = slurm_check(self.app, image)
        sbatch = SBATCH_HEAD + sline + f"""module load singularity >/dev/null 2>&1
echo "image={image}"
singularity exec {image} /usr/container/bin/code --version | head -1 | sed 's/^/code: /'
singularity exec {image} /usr/container/bin/code tunnel user show 2>&1 | head -1 | sed 's/^/tunnel: /'
# sbatch needs the node's slurm.conf, which the app's script prepares; here
# check the client is installed and the --export=NONE defaults are set.
singularity exec --cleanenv {image} sh -c 'test -x /usr/bin/sbatch && echo sbatch=ok; echo "export=$SBATCH_EXPORT"; test -f /etc/profile.d/slurm-export.sh && echo profile=ok' 2>&1 | sed 's/^/slurm: /'
"""
        job, out = poc_job(f"vscode_{slug(key)}", sfiles, sbatch, timeout_min=10)
        version = re.match(r"VS Code (\S+),", key).group(1)
        ok = (SLURM_OK.search(out) and re.search(rf"^code: code {re.escape(version)}\b", out, re.M) and re.search(r"^tunnel: \S", out, re.M)
              and "slurm: sbatch=ok" in out and "slurm: export=NONE" in out and "slurm: profile=ok" in out)
        return bool(ok), job, out


def latest_rstudio():
    out = run(["curl", "-sSI", "-m", "30", "https://rstudio.org/download/latest/stable/server/jammy/rstudio-server-latest-amd64.deb"])
    loc = [l.split(None, 1)[1].strip() for l in out.splitlines() if l.lower().startswith("location:")]
    m = re.search(r"rstudio-server-(\d+\.\d+\.\d+)-(\d+)-amd64\.deb$", loc[-1] if loc else "")
    if not m:
        raise RuntimeError(f"could not determine the latest RStudio Server (redirect: {loc})")
    return f"{m.group(1)}+{m.group(2)}"


PLUGINS = {p.app: p for p in (RStudio(), Jupyter(), VSCode())}


# --------------------------------------------------------------------------- ood modules
PUBLISH = REPO / ".github/ood-modules/publish.py"   # paths and servers: see its docstring
HOST_MODULES_EVERY = dt.timedelta(days=7)


def app_images():
    """Every image the apps with a terminal offer (their script.sh.erb on the checkout)."""
    out = []
    for app in ("jupyter", "rstudio_bioconductor_321", "vscode_cli_tunnel", "igv"):
        text = (REPO / app / "template/script.sh.erb").read_text()
        out += re.findall(r'(/ijc/PUBLIC/DATA/images/[^"\s]+\.sif)', text)
    return sorted(set(out))


def publish_modules():
    """`module load ood/<app>/<version>` for the images on the checkout (.github/ood-modules)."""
    out = run([sys.executable, str(PUBLISH), "--repo", str(REPO), "--ssh-host", cfg["SSH_HOST"]])
    log("ood modules: " + "; ".join(l for l in out.splitlines() if l.startswith(("published", "removed"))))


def refresh_host_modules(force=False):
    """Which cluster modules work inside each app image (host_modules.py, run as
    a job on the POC cluster), installed as host-modules/ next to the ood
    modules on every server (publish.py --host-modules). Weekly, and whenever
    the set of images changes."""
    images = app_images()
    stamp = STATE / "host-modules.stamp"
    prev = stamp.read_text().split("\n", 1) if stamp.exists() else ["", ""]
    age = dt.datetime.now() - dt.datetime.fromtimestamp(stamp.stat().st_mtime) if stamp.exists() else None
    if not force and prev[1:] == ["\n".join(images)] and age is not None and age < HOST_MODULES_EVERY:
        return
    log(f"host modules: testing the cluster's modules in {len(images)} images")
    head = SBATCH_HEAD.replace("#SBATCH -c 2\n#SBATCH --mem=8G\n", "#SBATCH -c 8\n#SBATCH --mem=16G\n")
    # The result goes to the shared home (the job's own folder is removed after it).
    res = f".cache/ood-publish/host-modules-{RUN_ID}"
    sbatch = (head + "module load singularity >/dev/null 2>&1\n"
              f"rm -rf ~/{res} && /usr/bin/python3 -I ./host_modules.py ~/{res} "
              f"{' '.join(shlex.quote(i) for i in images)} && echo 'host-modules: done'\n")
    job, out = poc_job("host_modules", {"host_modules.py": REPO / ".github/ood-modules/host_modules.py"},
                       sbatch, timeout_min=300)
    try:
        if "host-modules: done" not in out:
            raise RuntimeError(f"host_modules.py job {job} failed:\n{out[-3000:]}")
        log(run([sys.executable, str(PUBLISH), "--ssh-host", cfg["SSH_HOST"], "--host-modules", res]).strip())
    finally:
        cluster(f"rm -rf {shlex.quote(res)}", check=False)
    stamp.write_text(dt.datetime.now().isoformat() + "\n" + "\n".join(images))
    log("host modules: " + "; ".join(l for l in out.splitlines() if "modules usable" in l))


# --------------------------------------------------------------------------- reports for the helpdesk
# The apps drop a small file here when they work around a problem with a
# user's setup (ood_helpdesk_report in ood_slurm.sh): jobs on the nodes cannot
# send mail. Users can add files but not list or read the folder; the file's
# owner (real ownership on BeeGFS, not its text) says who reported.
REPORTS_BOX = "/mnt/beegfs/public/.ood-reports"
HELPDESK_EMAIL = "helpdesk@carrerasresearch.org"

REPORTS_READ = r'''
import json, os, pwd, shutil, stat, sys
box = sys.argv[1]
if not os.path.isdir(box):
    os.makedirs(box)
    try:
        shutil.chown(box, group="hpc_admin")
    except Exception:
        pass
    os.chmod(box, 0o3773)   # others: add files only; new files get the folder's group; only the owner removes
out = []
for name in sorted(os.listdir(box))[:500]:
    p = os.path.join(box, name)
    try:
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 4000:
            out.append({"file": name, "bad": True}); continue
        try:
            owner = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            owner = str(st.st_uid)
        out.append({"file": name, "owner": owner, "text": open(p, errors="replace").read()})
    except OSError as e:
        out.append({"file": name, "bad": True, "error": str(e)})
print(json.dumps(out))
'''

REPORTS_REMOVE = r'''
import json, os, shutil, sys
box = sys.argv[1]
for name in json.loads(sys.argv[2]):
    p = os.path.join(box, os.path.basename(name))
    try:
        shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
    except OSError:
        pass
'''

REPORT_HELP = {
    "conda": """What it means for them: nothing stopped working. The app kept their conda
environments where they always were (~/jupyterlab_ood/dot-conda). But they do
not get what the December 2026 update added: environments shared with VS Code,
Slurm jobs and the cluster's conda, and Jupyter kernels created automatically.
Their session card shows a note saying that the helpdesk will contact them.

What to do: make ~/.conda a real folder in their home, or a link to a folder
under /ijc, that they can write to. If it "cannot be written", check the quota
and the permissions of the home first: folders made while the home's access
list was wrong keep the wrong one. This shows which folders are affected (run
it as the user; it changes nothing):

  su - USER -c /opt/ohpc/pub/apps/ood/bin/ood-check-home

From the next Jupyter Lab session after that, their existing environments are
linked into ~/.conda/envs automatically; nothing has to be reinstalled.""",
}


def collect_reports(to=None):
    """Mail the helpdesk the reports the apps dropped in REPORTS_BOX, then remove them."""
    to = to or cfg.get("HELPDESK_EMAIL", HELPDESK_EMAIL)
    found = json.loads(cluster(f"python3 - {shlex.quote(REPORTS_BOX)}", input=REPORTS_READ).strip().splitlines()[-1])
    clean = lambda s: re.sub(r"[^\x20-\x7e\u00a0-\uffff]", " ", str(s))[:400]
    by_kind = {}
    seen = set()
    for r in sorted(found, key=lambda r: r["file"], reverse=True):   # newest first (the name has the date)
        if r.get("bad"):
            continue
        f = dict(l.split("=", 1) for l in r["text"].splitlines() if "=" in l)
        # One line per user and cause: the app's own once-a-month stamp is in
        # the user's home, which may be the very thing that is broken.
        if (r["owner"], f.get("kind"), f.get("text")) in seen:
            continue
        seen.add((r["owner"], f.get("kind"), f.get("text")))
        kind = f.get("kind") if f.get("kind") in REPORT_HELP else "other"
        by_kind.setdefault(kind, []).append(
            f"- {clean(r['owner'])}: {clean(f.get('text', '(no description)'))}\n"
            f"  {clean(f.get('app', '?'))} on {clean(f.get('host', '?'))}, job {clean(f.get('job', '?'))}, {clean(f.get('date', '?'))}")
    if by_kind:
        users = sorted({r["owner"] for r in found if not r.get("bad")})
        parts = []
        if "conda" in by_kind:
            parts.append("These users started Jupyter Lab in OnDemand (or a Slurm job with `module load ood/jupyter`)\n"
                         "and their conda folder, ~/.conda, could not be used inside the app's container:\n\n"
                         + "\n".join(by_kind["conda"]) + "\n\n" + REPORT_HELP["conda"])
        if "other" in by_kind:
            parts.append("Other reports from the OnDemand apps:\n\n" + "\n".join(by_kind["other"]))
        text = ("\n\n".join(parts) + "\n\nEach user is reported at most once a month for the same cause.\n\n-- \n"
                "Sent automatically by the OnDemand release bot (.github/release-bot in the onDemand repository).\n")
        subject = f"OnDemand: a user's setup needs attention ({', '.join(users[:5])}{', ...' if len(users) > 5 else ''})"
        send_mail(to, subject, text)
        log(f"helpdesk reports: mailed {sum(len(v) for v in by_kind.values())} to {to} ({', '.join(users)})")
    if found:   # only after the mail went out
        cluster(f"python3 - {shlex.quote(REPORTS_BOX)} {shlex.quote(json.dumps([r['file'] for r in found]))}", input=REPORTS_REMOVE)
    return len(found)


# --------------------------------------------------------------------------- flow
def summary_of(out):
    keep = r"^(node=|gpu:|gpu_matmul:|gpu_nms:|listening|sign_in|do_sign_in|ide:|rsession:|imports:|cellranger:|login|api_status|lab:|kernel|image=|code:|tunnel:|slurm:|scverse:|usersite:|torchvision:|ood-slurm:)"
    return "\n".join(l[:160] for l in out.splitlines() if re.match(keep, l))


def release(plugin, rel, onto=None):
    """Build, upload, add and POC-test one release.

    Normally on a new branch off master, ending in a PR. With onto=BRANCH the
    version is committed onto that existing branch instead (e.g. a PR still
    in review) and no PR or email is made; failures still raise.
    """
    branch = onto or f"release-bot/{plugin.app}-{rel.short}"
    if not onto and remote_branch_exists(branch):
        log(f"[{plugin.app}] {branch} already exists (PR pending); skipping")
        return
    check_disk(plugin.app)
    ctx = plugin.build_context(rel) if hasattr(plugin, "build_context") else REPO / plugin.app
    sif = STATE / "build" / rel.image
    versions = apptainer_build(sif, REPO / plugin.app / rel.deffile, rel.build_args, ctx)
    log(f"image versions: {versions}")
    if hasattr(plugin, "label_after_build"):
        plugin.label_after_build(rel, versions)
    sha = upload(sif, rel.image)
    sif.unlink()

    if not onto:
        run(["git", "checkout", "-q", "-b", branch], cwd=REPO)
    plugin.patch(rel)
    retired = getattr(rel, "retire", [])
    replaced = "".join(f"\n- {label} ({image})" for label, image in retired)
    run(["git", "-c", "user.name=ood release bot", "commit", "-qam",
         f"{plugin.title}: add {rel.summary}\n\nImage {IMAGES}/{rel.image} (sha256 {sha}), built by "
         f".github/release-bot from {plugin.app}/{rel.deffile} and tested on ood-poc."
         + (f"\n\nReplaces images unused for {plugin.UNUSED_DAYS} days; their saved sessions and modules "
            f"open the new image:{replaced}" if retired else "")], cwd=REPO)
    run(["git", "push", "-q", "origin", f"HEAD:refs/heads/{branch}"], cwd=REPO)

    publish_to_poc(branch)
    ok, job, out = plugin.poc_test(rel.key)
    image_versions = "\n".join(f"{k}={v}" for k, v in versions.items())
    if not ok:
        raise RuntimeError(f"ood-poc test of {rel.summary} failed (POC job {job}).\nBranch {branch} and image "
                           f"{IMAGES}/{rel.image} were left in place.\n\n{out}")
    if retired:
        plugin.check_replaced(rel)
    if onto:
        log(f"[{plugin.app}] added {rel.summary} onto {onto}; ood-poc test passed (job {job})\n"
            f"{image_versions}\n{summary_of(out)}")
        return
    body = (f"Automated by `.github/release-bot/release_bot.py`.\n\n"
            f"- Image: `{IMAGES}/{rel.image}` (sha256 `{sha}`), built from `{plugin.app}/{rel.deffile}` "
            f"with {', '.join(f'`{k}={v}`' for k, v in rel.build_args.items())}\n"
            f"- Adds **{rel.label}** to *{plugin.title}*; the form default is unchanged.\n"
            + (f"- **Replaces** these images, which nobody started in the last {plugin.UNUSED_DAYS} days. "
               f"They leave the select; sessions saved with them, their short names and their "
               f"`module load ood/{plugin.app}/<version>` now open the new image (checked on ood-poc). "
               f"Their image files stay on disk, so running sessions are unaffected:{replaced}\n"
               if retired else "")
            + "".join(f"\n{n}" for n in getattr(rel, "notes", [])) + "\n\n"
            f"Image versions:\n```\n{image_versions}\n```\n"
            f"Tested on **ood-poc**: branch published to the POC portal, job script rendered from the files "
            f"the POC serves and run on `{cfg['POC_PARTITION']}` (job {job}):\n```\n{summary_of(out)}\n```\n"
            f"ood-poc still serves this branch, so you can click through it there before merging. "
            f"Merging publishes to production in place (no restart).")
    pr = run(["gh", "pr", "create", "-R", REPO_SLUG, "--base", "master", "--head", branch,
              "--title", f"{plugin.title}: add {rel.summary}", "--body", body], cwd=REPO).strip()
    notify(f"{plugin.title}: {rel.summary} is ready - review and merge",
           f"{rel.summary} was built, uploaded and passed the test on ood-poc.\n\n"
           f"Manual step: review and merge the pull request:\n  {pr}\n\n"
           f"ood-poc serves the branch now if you want to try it first. Merging publishes it on the "
           f"production portal (in place, no restart). The default version stays as it is.\n\n{summary_of(out)}")
    log(f"[{plugin.app}] done: {pr}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", choices=sorted(PLUGINS))
    ap.add_argument("--test-existing", metavar="APP:VERSION")
    ap.add_argument("--ref", default="master", help="onDemand ref to test or dry-run against")
    ap.add_argument("--onto", metavar="BRANCH", help="add new versions onto this existing branch (no PR, no email)")
    ap.add_argument("--target", choices=["ood-poc", "production"], default="ood-poc",
                    help="with --test-existing: test what this portal serves, on its cluster")
    ap.add_argument("--gpu", action="store_true", help="with --test-existing jupyter:... on production: use a GPU node")
    ap.add_argument("--collect-reports", action="store_true",
                    help="only mail the helpdesk the reports the apps left (see REPORTS_BOX)")
    ap.add_argument("--publish-modules", action="store_true",
                    help="only publish the ood modules and re-test the cluster modules in the images (from --ref)")
    a = ap.parse_args()
    if a.onto:
        a.ref = a.onto
    elif a.ref != "master" and not (a.dry_run or a.test_existing or a.publish_modules):
        sys.exit("--ref is only for --dry-run and --test-existing; releases start from master (or use --onto)")

    (STATE / "logs").mkdir(parents=True, exist_ok=True)
    (STATE / "build").mkdir(parents=True, exist_ok=True)
    for line in CONF.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    if "NOTIFY_EMAIL" not in cfg:
        sys.exit(f"set NOTIFY_EMAIL in {CONF}")
    lock = open(STATE / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("another release_bot.py run is in progress")

    if a.collect_reports:
        log(f"helpdesk reports: {collect_reports()} found")
        return 0

    if a.publish_modules:
        checkout(a.ref)
        publish_modules()
        refresh_host_modules(force=True)
        return 0

    if a.test_existing:
        app, key = a.test_existing.split(":", 1)
        plugin = PLUGINS[app]
        try:
            checkout(a.ref)
            key = resolve_key(app, key)
            if a.target == "production":
                TARGET.update(name="production", ns="production", gpu=a.gpu,
                              partition=cfg.get("PROD_GPU_PARTITION", "test-gpu") if a.gpu else cfg.get("PROD_PARTITION", "test2"))
            else:
                publish_to_poc(a.ref)
            ok, job, out = plugin.poc_test(key)
        except Exception as e:
            notify(f"release bot: ood-poc test of {app}:{key} FAILED", f"{e}\n\n{traceback.format_exc()}")
            raise
        log(f"{TARGET['name']}{' GPU' if TARGET['gpu'] else ''} test of {app}:{key}: {'passed' if ok else 'FAILED'}\n{summary_of(out)}")
        if not ok:  # only failures need the maintainer
            notify(f"release bot: ood-poc test of {app}:{key} FAILED",
                   f"Test run only (--test-existing {app}:{key}, ref {a.ref}); nothing was built or changed.\n"
                   f"POC job {job}.\n\n{out}")
        return 0 if ok else 1

    failed = False
    if not a.dry_run and not a.onto and a.ref == "master" and not a.only:
        for step in (collect_reports, publish_modules, refresh_host_modules):
            try:
                checkout("master")
                step()
            except Exception as e:
                failed = True
                log(f"[{step.__name__}] FAILED: {e}")
                notify(f"release bot: {step.__name__} FAILED",
                       f"{e}\n\nThe apps keep working; only the reports for the helpdesk, `module load ood/...` or "
                       f"the cluster modules inside the apps' containers are not updated.\n\n{traceback.format_exc()[-3000:]}")
    for name, plugin in PLUGINS.items():
        if a.only and name != a.only:
            continue
        try:
            checkout(a.ref)
            for rel in plugin.detect():
                log(f"[{name}] new: {rel.summary} -> {rel.image}")
                if not a.dry_run:
                    release(plugin, rel, onto=a.onto)
                    checkout(a.ref)
        except Exception as e:
            failed = True
            log(f"[{name}] FAILED: {e}")
            notify(f"release bot: {plugin.title} FAILED",
                   f"{e}\n\nManual step: read the log, fix the cause, then re-run\n"
                   f"  systemctl --user start ood-release-bot.service\n\n{traceback.format_exc()[-3000:]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
