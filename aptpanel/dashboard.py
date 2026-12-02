from html import escape

from . import __version__

STYLE = """
:root{color-scheme:dark;font:16px system-ui;background:#101820;color:#f1f5f9}
body{max-width:72rem;margin:3rem auto;padding:0 1rem}
header{display:flex;justify-content:space-between;align-items:center;gap:1rem}
a{color:#8ce0cb}form{margin:1rem 0}label{display:block;margin:.7rem 0}
button,input{font:inherit;padding:.5rem;border-radius:.35rem}
button{cursor:pointer;background:#8ce0cb;color:#102923;border:0}
button:disabled{cursor:not-allowed;background:#39434c;color:#c0c8ce}
.actions{display:flex;gap:.4rem;flex-wrap:wrap}.actions form{margin:0}
section{background:#1a2732;border:1px solid #384750;border-radius:.8rem;padding:1rem}
.grid{display:grid;gap:1rem;grid-template-columns:repeat(auto-fit,minmax(15rem,1fr));margin:1rem 0}
strong{font-size:2rem}table{width:100%;text-align:left;border-collapse:collapse}
th,td{border-bottom:1px solid #384750;padding:.5rem;overflow-wrap:anywhere}
textarea{width:100%;box-sizing:border-box;font:inherit;display:block}
code,pre{overflow-wrap:anywhere;white-space:pre-wrap}
"""

SCRIPT = """
const status = document.querySelector('#status');
const format = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 1});
function renderProcesses(id, processes, scale, suffix) {
  const body = document.getElementById(id);
  body.replaceChildren();
  for (const process of processes) {
    const row = body.insertRow();
    for (const value of [process.pid, process.name, format.format(process.value / scale) + suffix]) {
      row.insertCell().textContent = value;
    }
  }
}
async function refresh() {
  try {
    if (document.hidden) return;
    const response = await fetch('/api/metrics', {signal: AbortSignal.timeout(3000)});
    if (response.status === 401) { location.reload(); return; }
    if (!response.ok) throw new Error();
    const data = await response.json();
    for (const key of ['cpu', 'memory', 'disk']) {
      document.getElementById(key).textContent = data[key] === null ? '—' : format.format(data[key]) + '%';
    }
    renderProcesses('cpu_processes', data.cpu_processes, 1, '%');
    renderProcesses('memory_processes', data.memory_processes, 1024 ** 2, ' MiB');
    status.textContent = '更新时间 ' + new Date().toLocaleTimeString('zh-CN');
  } catch {
    status.textContent = '暂时无法获取实时数据';
  } finally {
    setTimeout(refresh, document.hidden ? 5000 : 1000);
  }
}
refresh();
"""


def navigation(username):
    return (f'<header><div><h1>AptPanel</h1><p>v{__version__} · {escape(username)}</p></div>'
            '<form method="post" action="/logout"><button>退出登录</button></form></header>'
            '<nav><a href="/">概览</a> · <a href="/environment">运行环境</a>'
            ' · <a href="/php">PHP 扩展</a> · <a href="/sites">网站管理</a> · <a href="/databases">数据库</a>'
            ' · <a href="/certificates">证书管理</a> · <a href="/files/">文件管理</a>'
            ' · <a href="/settings">面板设置</a></nav>')


def overview(username):
    cards = "".join(f'<section><h2>{label}</h2><strong id="{key}">—</strong></section>'
                    for key, label in (("cpu", "CPU"), ("memory", "内存"), ("disk", "根文件系统")))
    tables = "".join(
        f'<section><h2>{title}</h2><table><thead><tr><th>PID</th><th>进程</th>'
        f'<th>{metric}</th></tr></thead><tbody id="{key}"></tbody></table></section>'
        for key, title, metric in (("cpu_processes", "CPU 占用最高的进程", "CPU 占用（单核为 100%）"),
                                   ("memory_processes", "内存占用最高的进程", "常驻内存（RSS）")))
    return (navigation(username) + '<h2>概览</h2><p id="status">正在获取实时数据</p>'
            f'<div class="grid">{cards}</div><div class="grid">{tables}</div>'
            '<script src="/overview.js" defer></script>')
