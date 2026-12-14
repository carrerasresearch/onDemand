// "Add files by browsing": OnDemand's path selector fills one field with one
// path. Here every file picked in it (several with Ctrl/Shift-click) is added
// as a line of the Files list instead, and the browse field is emptied again.
const FILES = "batch_connect_session_context_files";
const BROWSE = "batch_connect_session_context_files_browse";
const SELECTOR = BROWSE + "_path_selector";
const WANTED = /\.(mcool|bw|bigwig|bed|bed\.gz|bed\.bgz)$/i;

function toPath(url, filesPath) {
  let p = url.startsWith(filesPath) ? url.slice(filesPath.length) : url;
  try { p = decodeURIComponent(p); } catch (e) { /* keep it as it is */ }
  return ("/" + p).replace(/\/+/g, "/");
}

// Files selected in the browser's table (none if DataTables isn't reachable).
function selectedFiles(modal) {
  try {
    const rows = $("#" + modal.dataset.tableId).DataTable().rows({ selected: true }).data().toArray();
    return rows.filter((r) => r.type === "f" && r.url).map((r) => toPath(r.url, modal.dataset.filesPath));
  } catch (e) {
    return [];
  }
}

function addFiles(paths) {
  const files = document.getElementById(FILES);
  const have = files.value.split(/\r?\n/).map((l) => l.trim()).filter((l) => l);
  for (const p of paths) {
    if (WANTED.test(p) && !have.includes(p)) have.push(p);
  }
  files.value = have.join("\n");
  files.dispatchEvent(new Event("change", { bubbles: true }));
}

const modal = document.getElementById(SELECTOR);
const button = modal && document.getElementById(modal.dataset.selectButtonId);
if (button) {
  button.addEventListener("click", () => {
    const picked = selectedFiles(modal);
    // OnDemand's own handler writes the last clicked path into the browse
    // field; once it has, move that and the selected files into Files.
    setTimeout(() => {
      const browse = document.getElementById(BROWSE);
      const last = browse.value.trim();
      const paths = picked.length ? picked : [last];
      if (paths.some((p) => WANTED.test(p))) {
        addFiles(paths);
        browse.value = "";
      }
    }, 0);
  });
}
