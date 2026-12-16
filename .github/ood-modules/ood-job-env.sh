# ood-job-env.sh - jobs submitted from an OnDemand app's terminal get the
# environment of the node they run on.
#
# Published by publish.py as ROOT/lib/ood-job-env.sh. The apps' Slurm wrappers
# (.github/ood-checks/ood_slurm.sh) submit jobs with the login environment of
# the app's node (e02/e04: Ubuntu) and set this file as the job's BASH_ENV, so
# bash reads it before the job script. A job can run on a node with another OS
# (c01/c02: CentOS 7), whose Lmod is elsewhere: there `module` would not exist
# and the locale would be one CentOS lacks. On such a node, this replaces what
# the app node's login profile set with the login environment of the cluster's
# login node for that OS (job-env/<os>.sh, captured on minastirith by
# publish.py: exactly what a job submitted from a cluster shell gets), or, if
# there is none for this OS, with this node's own login profile. Variables the
# user passed on purpose (sbatch --export=NAME) are kept. Then it hands over to
# the Lmod start-up file that bash would have read as BASH_ENV (which defines
# `module`). On a node with the same OS as the app's, it only hands over.
#
#   bash ood-job-env.sh --capture   print this host's login environment (system
#                                   profile only, not the user's dot files) as a
#                                   script; publish.py saves it as job-env/<os>.sh
#
# Sourced into users' job scripts: it prints nothing, never exits, and leaves
# no variables of its own behind.

_ood_job_env_capture() {
  # An empty environment, as at login (no SLURM_*: some profiles skip their
  # module set-up inside jobs). Without the variables naming the user, so that
  # the result is the same for everyone.
  env -i HOME="$HOME" USER="$(id -un)" LOGNAME="$(id -un)" SHELL=/bin/bash TERM=dumb \
      PATH=/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin \
      bash --noprofile --norc -c '
    . /etc/profile >/dev/null 2>&1 </dev/null
    for n in $(compgen -e); do
      case "$n" in
        HOME|USER|LOGNAME|SHELL|TERM|PWD|OLDPWD|SHLVL|_|MAIL|HOSTNAME|HIST*|XDG_*|SSH_*|DISPLAY|SLURM_*) continue ;;
      esac
      v="${!n}"
      case "$v" in *"$HOME"*|*"/$USER/"*|*"/$USER") continue ;; esac
      printf "export %s=%q\n" "$n" "$v"
    done
    for f in $(declare -F -x | awk "{print \$3}"); do declare -f "$f"; echo "export -f $f"; done' 2>/dev/null
}

_ood_job_env_apply() {
  local _ood_tag _ood_snap _ood_env _ood_n _ood_kept=() _ood_kv
  _ood_tag="$(. /etc/os-release 2>/dev/null; echo "${ID:-}-${VERSION_ID:-}")"
  if [ -z "${OOD_JOB_ENV_OS:-}" ] || [ "$_ood_tag" = "$OOD_JOB_ENV_OS" ]; then
    BASH_ENV="${OOD_JOB_BASH_ENV:-}"
    return 0
  fi
  _ood_snap="${BASH_SOURCE[0]%/*}/job-env/$_ood_tag.sh"
  if [ -r "$_ood_snap" ]; then
    _ood_env="$(cat "$_ood_snap" 2>/dev/null)"
  else
    _ood_env="$(_ood_job_env_capture)"
  fi
  [ -n "$_ood_env" ] || { BASH_ENV="${OOD_JOB_BASH_ENV:-}"; return 0; }
  for _ood_n in ${OOD_JOB_ENV_KEEP:-}; do
    [ -n "${!_ood_n+x}" ] && _ood_kept+=("$_ood_n=${!_ood_n}")
  done
  for _ood_n in ${OOD_JOB_ENV_VARS:-}; do unset "$_ood_n" 2>/dev/null || true; done
  unset -f module ml 2>/dev/null || true
  unset BASH_ENV
  eval "$_ood_env" 2>/dev/null || true
  [ ${#_ood_kept[@]} -gt 0 ] && for _ood_kv in "${_ood_kept[@]}"; do export "$_ood_kv" 2>/dev/null || true; done
  return 0
}

# (Run, not sourced: as a file, or from stdin, where BASH_SOURCE is empty.)
if [ "${1:-}" = "--capture" ] && { [ ${#BASH_SOURCE[@]} -eq 0 ] || [ "${BASH_SOURCE[0]}" = "$0" ]; }; then
  _ood_job_env_capture
else
  _ood_job_env_apply
  unset OOD_JOB_ENV_OS OOD_JOB_ENV_VARS OOD_JOB_ENV_KEEP OOD_JOB_BASH_ENV
  unset -f _ood_job_env_apply _ood_job_env_capture
  if [ -n "${BASH_ENV:-}" ] && [ -r "$BASH_ENV" ]; then export BASH_ENV; . "$BASH_ENV"; else unset BASH_ENV; fi
fi
