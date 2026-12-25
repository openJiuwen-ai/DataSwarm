"use strict";
const el = id => document.getElementById(id);
const endpoint = document.querySelector('meta[name="settings-api"]').content;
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
  el("settings").hidden = false;
}

async function send(action) {
  if (busy || (action !== "read" && revision === undefined)) return;
  el("retry").hidden = true;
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
    const res = await fetch(test ? endpoint + ":test" : endpoint, {
      method: read ? "GET" : test ? "POST" : "PUT",
      headers: read ? {} : {"Content-Type": "application/json"},
      body: read ? undefined : JSON.stringify(body),
      cache: "no-store", redirect: "error", credentials: "omit", signal: AbortSignal.timeout(20000)
    });
    const payload = await res.json();
    // /v1 的应答：成功时配置在 data 里，失败时说明在 error.message 里
    const data = res.ok ? payload.data : payload.error;
    if (!res.ok || !data) {
      status((data && data.message) || "请求未完成，请重新读取配置。", true);
      return;
    }
    if (!test) {
      if (!Number.isInteger(data.revision)) throw new Error("Invalid settings response");
      show(data);
    }
    status(test ? "连接测试通过。草稿尚未保存。" : read ? "已读取当前配置。" : "已保存，新操作将使用当前配置。");
  } catch {
    status("未收到知识服务的确认，请检查连接并重新读取配置。", true);
  } finally {
    busy = false;
    el("retry").hidden = revision !== undefined;
    controls.forEach(node => {node.disabled = false;});
    syncFields();
  }
}

el("settings").onsubmit = event => {event.preventDefault(); send("save");};
el("enabled").onchange = syncFields;
el("clear").onchange = syncFields;
el("retry").onclick = el("reload").onclick = () => send("read");
el("test").onclick = () => send("test");
window.addEventListener("pagehide", () => {el("password").value = "";});

function start() {
  const local = ["127.0.0.1", "localhost", "[::1]"];
  let target;
  try {
    target = new URL(endpoint);
  } catch {
    status("知识服务地址无效，请检查插件配置。", true);
    return;
  }
  if ((target.protocol !== "https:" && !(target.protocol === "http:" && local.includes(target.hostname))) ||
      (local.includes(target.hostname) && !local.includes(location.hostname))) {
    status("无法访问当前实例。请为知识服务配置浏览器可访问的 HTTPS 公共地址。", true);
    return;
  }
  el("instance").textContent = "知识服务 · " + target.origin;
  send("read");
}

start();
