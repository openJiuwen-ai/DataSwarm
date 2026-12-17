"use strict";
const el = id => document.getElementById(id);
const endpoint = new URL("../../api/dataagent/semantic/graph-config", location.href);
let token = "";
let revision;
let busy = false;

function status(message, failed = false) {
  el("status").textContent = message;
  el("status").classList.toggle("error", failed);
}

function syncFields() {
  const enabled = el("enabled").checked;
  el("switchLabel").textContent = enabled ? "启用" : "停用";
  if (enabled) el("clear").checked = false;
  el("clear").disabled = enabled || busy;
  el("password").disabled = el("clear").checked || busy;
  if (el("clear").checked) el("password").value = "";
}

function show(config) {
  revision = config.revision;
  for (const key of ["uri", "username", "database"]) el(key).value = config[key];
  el("enabled").checked = config.enabled;
  el("password").value = "";
  el("password").placeholder = config.password_set ? "留空保留当前密码" : "请输入密码";
  el("passwordHint").textContent = config.password_set
    ? "已保存密码。更换连接地址、数据库或用户名时请重新输入。" : "尚未保存密码。";
  el("clear").checked = false;
  el("access").hidden = true;
  el("settings").hidden = false;
}

async function send(action) {
  if (busy) return;
  busy = true;
  const read = action === "read";
  const test = action === "test";
  const body = {revision, enabled: el("enabled").checked};
  for (const key of ["uri", "username", "database"]) body[key] = el(key).value.trim();
  if (el("clear").checked) body.clear_password = true;
  else if (el("password").value) body.password = el("password").value;
  const controls = document.querySelectorAll("input, button");
  controls.forEach(node => {node.disabled = true;});
  status(read ? "正在读取配置…" : test ? "正在测试连接…" : "正在保存配置…");
  try {
    const res = await fetch(endpoint.href + (test ? "/test" : ""), {
      method: read ? "GET" : "POST",
      headers: {Authorization: "Bearer " + token, "Content-Type": "application/json"},
      body: read ? undefined : JSON.stringify(body),
      cache: "no-store", redirect: "error", credentials: "omit", signal: AbortSignal.timeout(20000)
    });
    const data = await res.json();
    if (res.status === 403) {
      token = "";
      el("settings").hidden = true;
      el("password").value = "";
      el("access").hidden = false;
    }
    if (!res.ok) {
      status(data.detail || "请求未完成，请重新读取配置。", true);
      return;
    }
    if (!test) show(data);
    status(test ? "连接测试通过。草稿尚未保存。" : read ? "已读取当前配置。" : "已保存，新操作将使用当前配置。");
  } catch {
    status("未收到知识服务的确认，请检查连接并重新读取配置。", true);
  } finally {
    busy = false;
    controls.forEach(node => {node.disabled = false;});
    syncFields();
  }
}

el("access").onsubmit = event => {
  event.preventDefault();
  token = el("token").value.trim();
  el("token").value = "";
  send("read");
};
el("settings").onsubmit = event => {event.preventDefault(); send("save");};
el("enabled").onchange = syncFields;
window.addEventListener("pagehide", () => {
  token = "";
  el("password").value = "";
  el("token").value = "";
  el("settings").hidden = true;
  el("access").hidden = false;
  status("");
});
el("clear").onchange = syncFields;
el("reload").onclick = () => send("read");
el("test").onclick = () => send("test");
