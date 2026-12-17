#!/usr/bin/env python3
"""Publish the `module load ood/<app>/<version>` modules for the app images.

Reads the image tables of the apps (template/script.sh.erb, the same ones the
OnDemand apps use), then writes, as the nodes see them:

  MODULEPATH/ood/jupyter/<version>.lua, .../rstudio/<version>.lua  (+ .modulerc.lua: default = newest)
  MODULEPATH/ood/conda.lua      conda-forge conda for the envs in ~/.conda/envs
  ROOT/bin/ood-exec, ood-run, ood-shell; bin/<app>/python, Rscript, ... (run in the image)
  ROOT/bin/ood-check-home       checks that a home folder works for the apps (for users and the helpdesk)
  ROOT/lib/ood_slurm.sh         the cluster's Slurm inside the images (from .github/ood-checks)
  ROOT/lib/ood-shell.rc         start-up file of ood-shell's shell
  ROOT/lib/ood-job-env.sh       BASH_ENV of jobs submitted from the apps' terminals: the
                                environment of the node the job runs on
  ROOT/lib/job-env/<os>.sh      the login environment of SSH_HOST (the cluster's login
                                node), captured there: what jobs on nodes with its OS
                                get when submitted from a cluster shell
  ROOT/R/Rprofile.site, R/ood.R the RStudio app's R profile and helpers
  ROOT/catalog.tsv, README.md

MODULEPATH (/opt/ohpc/pub/modulefiles) is already on every node's MODULEPATH,
so users need no `module use`. ROOT is /opt/ohpc/pub/apps/ood. Both are on
/opt/ohpc/pub, of which there are two copies: minastirith's (the login node,
e02, the c nodes) and hpclogin-new's (e04, c04), at /usr/local/ohpc/pub on
both servers. Each copy gets the same files (HOSTS; hpclogin-new is reached
through SSH_HOST). Folders: group hpc_admin, group-writable.

Files it does not generate (lib/glibc2.17/libmunge.so.2, host-modules/) are
left alone; modulefiles and command wrappers for images no longer offered are
removed. An image the release bot replaced keeps its version name: its alias in
the app's table (e.g. "2026.11.2" => the new image) becomes an Lmod alias, so
`module load ood/jupyter/2026.11.2` loads the image that replaced it. Each file is replaced in one step, so running jobs see either the old
or the new one. The login node's Lmod reads a cache rebuilt hourly by cron
(/etc/cron.d/lmod-system-cache), so a new version can take up to an hour to
appear there; the compute nodes have no cache and see it at once.

  publish.py [--repo DIR] [--root DIR] [--modulepath DIR] [--ssh-host HOST] [--hosts H1,H2] [--dry-run]
  publish.py --host-modules DIR     install host_modules.py's output DIR (in the
                                    shared home) as ROOT/host-modules on every host
"""
import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
GPU_PARTITION = "test-gpu"
ROOT = "/opt/ohpc/pub/apps/ood"
MODULEPATH = "/opt/ohpc/pub/modulefiles"
HOSTS = "minastirith,hpclogin-new"
# Node path prefix -> the same folder on the servers (where /opt/ohpc/pub is
# NFS-exported from; on minastirith it is also a symlink to it).
SERVER_PATHS = {"/opt/ohpc/pub/": "/usr/local/ohpc/pub/"}
STAGE = ".cache/ood-publish"   # in the home, which the login hosts share

APPS = {
    # app dir, module name, commands run in the image, title
    "jupyter": ("jupyter", ["python", "python3", "pip", "pip3", "jupyter", "ipython", "conda", "uv",
                            "cellranger", "cellranger-arc"], "Jupyter Lab image"),
    "rstudio_bioconductor_321": ("rstudio", ["R", "Rscript"], "RStudio / Bioconductor image"),
}


def image_table(app_dir):
    """[(label, image, workdir_or_None)] in table order, and {alias: label}."""
    text = (app_dir / "template/script.sh.erb").read_text()
    rows = []
    for m in re.finditer(r'^    "([^"]+)" => (?:"([^"]+)"|\["([^"]+)", "([^"]+)"\]),$', text, re.M):
        rows.append((m.group(1), m.group(2) or m.group(3), m.group(4)))
    am = re.search(r"^  aliases = \{(.*)\}$", text, re.M)
    aliases = dict(re.findall(r'"([^"]+)" => "([^"]+)"', am.group(1))) if am else {}
    return rows, aliases


def version_of(label, image, aliases):
    """The module version: the image file's version (jupyter-cellranger_2026.11.2.sif ->
    2026.11.2, bioconductor_3.24.sif -> 3.24), else the short value saved sessions used
    (numeric ones first: "2026.02.1" before "cuda13"), else the Bioconductor version."""
    m = re.search(r"_(\d+(?:\.\d+)+)\.sif$", image)
    if m:
        return m.group(1)
    short = [a for a, l in aliases.items() if l == label]
    short.sort(key=lambda a: (not re.fullmatch(r"[\d.]+", a), a))
    if short:
        return short[0]
    m = re.search(r"Bioconductor (\d+\.\d+)", label)
    return m.group(1) if m else re.sub(r"[^A-Za-z0-9.]+", "-", label).strip("-").lower()


def lua(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def modulefile(dest, modulepath, mod, app_key, cmds, title, label, image, workdir, version, default):
    bioc = re.search(r"Bioconductor (\d+\.\d+)", label)
    examples = {
        "jupyter": f"""  python analysis.py                   # in the image (inside a Slurm job)
  ood-run -c 8 --mem 32G -t 4:00:00 -- python analysis.py
  ood-run --gpu -c 4 --mem 32G -- python train.py
  OOD_CONDA_ENV=myenv python x.py      # a conda env of ~/.conda/envs instead of the image's
  ood-shell -c 4 --mem 16G             # interactive shell in the image""",
        "rstudio": f"""  Rscript analysis.R                   # in the image (inside a Slurm job), with the
                                       # RStudio app's library for this version
  ood-run -c 8 --mem 32G -t 4:00:00 -- Rscript analysis.R
  ood-run -c 16 -- Rscript -e 'ood_reinstall_packages(ask = FALSE)'
  ood-shell -c 4 --mem 16G             # interactive shell in the image""",
    }[mod]
    lines = [
        f"-- Generated by .github/ood-modules/publish.py from the onDemand repo; do not edit here.",
        f"local root = {lua(dest)}",
        f'whatis("Name: ood/{mod}")',
        f'whatis("Version: {version}")',
        f"whatis({lua('Description: ' + title + ': ' + label)})",
        "help([[",
        f"{title} {version}{' (default)' if default else ''}: {label}",
        f"Image: {image}",
        "",
        f"Runs {', '.join(cmds)} inside the image the OnDemand app uses, set up the same way.",
        "Containers do not run on the login node: use these inside a Slurm job, or:",
        "",
        examples,
        "",
        f"More: {dest}/README.md",
        "]])",
        'family("ood")',
        'setenv("OOD_ROOT", root)',
        f'setenv("OOD_MODULEPATH", {lua(modulepath)})',
        f'setenv("OOD_APP", {lua(mod)})',
        f'setenv("OOD_IMAGE", {lua(image)})',
        f'setenv("OOD_IMAGE_LABEL", {lua(label)})',
        'setenv("OOD_MODULE", myModuleFullName())',
        f'setenv("OOD_GPU_PARTITION", {lua(GPU_PARTITION)})',
    ]
    if workdir:
        lines.append(f'setenv("OOD_R_WORKDIR", {lua(workdir)})')
    if bioc:
        lines.append(f'setenv("OOD_BIOC_VERSION", {lua(bioc.group(1))})')
    lines += ['prepend_path("PATH", pathJoin(root, "bin"))',
              f'prepend_path("PATH", pathJoin(root, "bin", {lua(mod)}))', ""]
    return "\n".join(lines)


CONDA_MODULE = """-- Generated by .github/ood-modules/publish.py; do not edit here.
-- conda for the environments in ~/.conda/envs (the ones the OnDemand apps use), from conda-forge.
local root = {root}
whatis("Name: ood/conda")
whatis("Description: conda (conda-forge) for the environments in ~/.conda/envs, the same ones the OnDemand apps use")
help([[
conda for the environments the OnDemand apps use (~/.conda/envs), from conda-forge.

  module load ood/conda
  conda activate myenv          # an env made in Jupyter, VS Code or here
  conda create -n myenv python=3.12 ipykernel   # appears as a kernel in Jupyter

Before running an env's programs in a job, clear libraries other modules set:
  module purge; module load ood/conda; conda activate myenv
]])
depends_on("Miniconda3/24.7.1-0")
setenv("CONDARC", pathJoin(root, "conda", "condarc"))
local home = os.getenv("HOME")
setenv("CONDA_ENVS_PATH", pathJoin(home, ".conda", "envs") .. ":" .. pathJoin(home, "jupyterlab_ood", "conda-envs"))
if (mode() == "load") then
  -- Envs the Jupyter app made before lived in jupyterlab_ood/dot-conda/envs,
  -- mounted as ~/.conda/envs: link them there, the path they were made for.
  execute{{cmd = 'source "$EBROOTMINICONDA3/etc/profile.d/conda.sh"; mkdir -p "$HOME/.conda/envs"; '
               .. 'for e in "$HOME"/jupyterlab_ood/dot-conda/envs/*/conda-meta; do [ -d "$e" ] || continue; e="${{e%/conda-meta}}"; '
               .. '[ -e "$HOME/.conda/envs/${{e##*/}}" ] || [ -L "$HOME/.conda/envs/${{e##*/}}" ] || ln -s "$e" "$HOME/.conda/envs/${{e##*/}}"; done',
          modeA = {{"load"}}}}
end
"""

CONDARC = """# conda settings for `module load ood/conda` (CONDARC): conda-forge only,
# like conda inside the OnDemand Jupyter images.
channels:
  - conda-forge
channel_priority: strict
auto_activate_base: false
"""


def shim(cmd):
    return f'#!/bin/sh\n# Generated by publish.py: {cmd} in the loaded ood module\'s image.\nexec "${{OOD_ROOT:-$(dirname "$0")/../..}}/bin/ood-exec" {shlex.quote(cmd)} "$@"\n'


def login_env(ssh_host):
    """{"job-env/<os>.sh": script}: SSH_HOST's login environment (system profile only),
    from ood-job-env.sh --capture run there. Jobs submitted from the apps' terminals
    that run on a node with SSH_HOST's OS get it (the CentOS c nodes, from minastirith)."""
    cmd = 'echo "$(. /etc/os-release; echo "${ID:-}-${VERSION_ID:-}")"; bash -s -- --capture'
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", ssh_host, cmd], input=(HERE / "ood-job-env.sh").read_text(),
                       capture_output=True, text=True)
    os_tag, _, text = r.stdout.partition("\n")
    if r.returncode or not re.fullmatch(r"[a-z0-9._-]+-[0-9.]+", os_tag) or "export -f module" not in text \
            or "\nexport PATH=" not in "\n" + text:
        raise SystemExit(f"cannot capture the login environment of {ssh_host}: {r.stderr.strip() or r.stdout[:300]}")
    return {f"job-env/{os_tag}.sh": f"# Generated by .github/ood-modules/publish.py: the login environment of {ssh_host}\n"
                                    f"# (system profile), for ood-job-env.sh. Do not edit here.\n" + text}


def build(repo, dest, modulepath, out, extra_root=None):
    """Write the files under out/root (-> ROOT) and out/modules (-> MODULEPATH)."""
    catalog = ["# module\tapp\timage\tlabel"]
    files = {}
    for app_dir_name, (mod, cmds, title) in APPS.items():
        rows, aliases = image_table(repo / app_dir_name)
        seen = set()
        for i, (label, image, workdir) in enumerate(rows):
            v = version_of(label, image, aliases)
            if v in seen:
                raise SystemExit(f"{app_dir_name}: two images map to version {v}")
            seen.add(v)
            files[f"modules/ood/{mod}/{v}.lua"] = modulefile(dest, modulepath, mod, app_dir_name, cmds, title, label, image,
                                                                 workdir, v, i == 0)
            catalog.append(f"ood/{mod}/{v}\t{mod}\t{image}\t{label}")
        first = version_of(*rows[0][:2], aliases)
        modulerc = f'module_version("ood/{mod}/{first}", "default")\n'
        # Images replaced by a newer one (the release bot's unused images): their
        # version stays loadable and loads the image that took their place.
        versions = {label: version_of(label, image, aliases) for label, image, _ in rows}
        for alias, label in aliases.items():
            if re.fullmatch(r"\d{4}\.\d{2}(\.\d+)*", alias) and alias not in seen and label in versions:
                modulerc += f'module_version("ood/{mod}/{versions[label]}", "{alias}")\n'
        files[f"modules/ood/{mod}/.modulerc.lua"] = modulerc
        for c in cmds:
            files[f"root/bin/{mod}/{c}"] = shim(c)
    files["modules/ood/conda.lua"] = CONDA_MODULE.format(root=lua(dest))
    files["root/conda/condarc"] = CONDARC
    for f in ("ood-exec", "ood-run", "ood-shell", "ood-check-home"):
        files[f"root/bin/{f}"] = (HERE / f).read_text()
    files["root/lib/ood-shell.rc"] = (HERE / "ood-shell.rc").read_text()
    files["root/lib/ood-job-env.sh"] = (HERE / "ood-job-env.sh").read_text()
    files["root/lib/ood_slurm.sh"] = (repo / ".github/ood-checks/ood_slurm.sh").read_text()
    files["root/R/Rprofile.site"] = (repo / "rstudio_bioconductor_321/template/ood-R/Rprofile.site").read_text()
    files["root/R/ood.R"] = (repo / "rstudio_bioconductor_321/template/ood-R/ood.R").read_text()
    files["root/catalog.tsv"] = "\n".join(catalog) + "\n"
    for rel, text in (extra_root or {}).items():
        files[f"root/lib/{rel}"] = text
    files["root/README.md"] = (HERE / "README.md").read_text().replace("@DEST@", dest)
    for rel, text in files.items():
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        p.chmod(0o775 if rel.startswith("root/bin/") else 0o664)
    return sorted(files), catalog


def server_path(path):
    for node, server in SERVER_PATHS.items():
        if path.startswith(node):
            return server + path[len(node):]
    return path


# Runs on each server (python3 >= 3.6), from the staged copy in the shared home.
INSTALL = r'''
import os, shutil, sys
os.umask(0o002)   # group-writable; new folders inherit the group (setgid)
stage = os.path.expanduser(STAGE)
for rel in NAMES:
    top, sub = rel.split("/", 1)
    dst = os.path.join(DEST[top], sub)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = os.path.join(os.path.dirname(dst), "." + os.path.basename(dst) + ".new")
    shutil.copyfile(os.path.join(stage, rel), tmp)
    try:
        os.chmod(tmp, 0o775 if rel.startswith("root/bin/") else 0o664)
    except OSError:
        pass   # CIFS (an older location) has fixed modes
    os.replace(tmp, dst)
names = set(NAMES)
for top, sub in (("modules", "ood"), ("root", "bin")):
    base = os.path.join(DEST[top], sub)
    for d, _, fs in os.walk(base, topdown=False):
        for f in fs:
            rel = top + "/" + os.path.relpath(os.path.join(d, f), DEST[top])
            if rel not in names:
                os.remove(os.path.join(d, f)); print("removed", rel)
        if d != base and not os.listdir(d):
            os.rmdir(d)
print("published", len(NAMES), "files to", DEST["root"], "and", DEST["modules"], "on", os.uname()[1])
'''

# Installs host_modules.py's output folder as ROOT/host-modules, in one rename.
INSTALL_TREE = r'''
import os, shutil
os.umask(0o002)
src, dest = os.path.expanduser(SRC), DEST
new, old = dest + ".new", dest + ".old"
shutil.rmtree(new, ignore_errors=True)
for d, _, fs in os.walk(src):
    os.makedirs(os.path.join(new, os.path.relpath(d, src)), exist_ok=True)
    for f in fs:
        shutil.copyfile(os.path.join(d, f), os.path.join(new, os.path.relpath(d, src), f))
shutil.rmtree(old, ignore_errors=True)
if os.path.exists(dest):
    os.rename(dest, old)
os.rename(new, dest)
shutil.rmtree(old, ignore_errors=True)
print("host-modules: published", len(os.listdir(dest)), "entries to", dest, "on", os.uname()[1])
'''


def on_host(ssh_host, host, script):
    """Run a python script on HOST (directly, or through SSH_HOST)."""
    cmd = ["ssh", "-o", "BatchMode=yes", ssh_host]
    cmd += ["python3", "-"] if host == ssh_host else ["ssh", "-o", "BatchMode=yes", host, "python3", "-"]
    r = subprocess.run(cmd, input=script, text=True, capture_output=True)
    print("\n".join(l for l in r.stdout.splitlines()))
    if r.returncode:
        print(f"{host}: failed\n{r.stderr}", file=sys.stderr)
    return r.returncode == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=str(HERE.parent.parent))
    ap.add_argument("--root", default=ROOT, help="the ood folder, as the nodes see it")
    ap.add_argument("--modulepath", default=MODULEPATH, help="MODULEPATH entry for the ood/ modulefiles")
    ap.add_argument("--ssh-host", default="minastirith")
    ap.add_argument("--hosts", default=HOSTS, help="servers of the copies of ROOT and MODULEPATH")
    ap.add_argument("--host-modules", metavar="DIR", help="install DIR (host_modules.py output) as ROOT/host-modules")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    hosts = [h for h in a.hosts.split(",") if h]
    if a.host_modules:
        dest = server_path(a.root) + "/host-modules"
        oks = [on_host(a.ssh_host, h, f"SRC, DEST = {a.host_modules!r}, {dest!r}\n" + INSTALL_TREE) for h in hosts]
        return 0 if all(oks) else 1
    with tempfile.TemporaryDirectory(prefix="ood-modules-") as tmp:
        out = Path(tmp) / "ood"
        names, catalog = build(Path(a.repo), a.root, a.modulepath, out, login_env(a.ssh_host))
        print("\n".join(catalog[1:]))
        dest = {"root": server_path(a.root), "modules": server_path(a.modulepath)}
        if a.dry_run:
            print(f"(dry run) would publish {len(names)} files to {dest} on {', '.join(hosts)}")
            return 0
        stage = f"{STAGE}/{os.getpid()}"
        subprocess.run(["ssh", "-o", "BatchMode=yes", a.ssh_host, f"mkdir -p {STAGE} && rm -rf {stage}"], check=True)
        r = subprocess.run(["scp", "-q", "-r", str(out), f"{a.ssh_host}:{stage}"], capture_output=True, text=True)
        if r.returncode:
            print(r.stderr, file=sys.stderr)
            return 1
        script = f"STAGE, NAMES, DEST = {stage!r}, {names!r}, {dest!r}\n" + INSTALL
        oks = [on_host(a.ssh_host, h, script) for h in hosts]
        subprocess.run(["ssh", "-o", "BatchMode=yes", a.ssh_host, f"rm -rf {stage}"])
    return 0 if all(oks) else 1


if __name__ == "__main__":
    sys.exit(main())
