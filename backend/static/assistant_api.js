// 設定 › 進階設定 › AI 助理的金鑰 (SP-2859, api/assistant.py keys_router, docs/assistant-api.md): one read and
// one write key of the owner's AI assistant (shown once; making a new one stops the old one) and what the
// write key did. Every text goes through t("settings.asst.*") (static/i18n/<locale>/settings.json).
(() => {
  const URL_ = "/api/v1/settings/assistant-keys";
  const box = document.getElementById("assistant");
  if (!box) return;
  const el = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const say = (m) => (typeof window.toast === "function" ? window.toast(m) : alert(m));
  const when = (iso) => new Date(iso).toLocaleString();
  const rows = [...box.querySelectorAll(".asst-key")];
  let keys = {};

  async function api(path, method) {
    const r = await fetch(URL_ + path, { method: method || "GET" });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const d = body.detail, e = new Error((d && (d.message || d.code)) || `${r.status}`);
      e.status = r.status;
      throw e;
    }
    return body;
  }

  const FIELDS = ["name", "date", "priority", "distance_km", "climbing_m"];
  function what(x) {
    const d = x.detail || {};
    if (x.action === "event_add") return t("settings.asst.did_event_add", { name: d.after?.name, date: d.after?.date });
    let text, more = d.summary;
    if (x.action === "event_edit") {
      text = t("settings.asst.did_event_edit", { name: d.name || x.ref });
      more = FIELDS.filter((k) => d.after && k in d.after).map((k) => t("settings.asst.field_change",
        { field: t(`settings.asst.field_${k}`), before: d.before?.[k] ?? "—", after: d.after[k] })).join(t("settings.asst.sep"));
    } else text = t(`settings.asst.did_${x.action}`);
    return more ? t("settings.asst.did_more", { text, more }) : text;
  }
  const logRow = (x) => `<div class="asst-row"><span class="meta">${esc(when(x.at))}</span> ${esc(what(x))}` +
    `${x.status < 400 ? "" : ` <b>${esc(t("settings.asst.refused"))}</b>`}</div>`;

  function show(s) {
    keys = s.keys;
    rows.forEach((r) => {
      const k = keys[r.dataset.kind];
      r.querySelector(".asst-state").textContent = !k ? t("settings.asst.none")
        : t(k.last_used_at ? "settings.asst.on_used" : "settings.asst.on_unused",
          { prefix: k.prefix, made: new Date(k.created_at).toLocaleDateString(), used: k.last_used_at ? when(k.last_used_at) : "" });
      r.querySelector(".asst-make").textContent = t(k ? "settings.asst.replace" : "settings.asst.make");
      r.querySelector(".asst-revoke").hidden = !k;
    });
    el("asst-log").innerHTML = s.log.length ? s.log.map(logRow).join("") : `<span class="meta">${esc(t("settings.asst.log_empty"))}</span>`;
  }

  const name = (kind) => t(`settings.asst.${kind}`);
  const fail = (e) => say(t("settings.debug.failed", { msg: e.message.slice(0, 80) }));

  rows.forEach((r) => {
    const kind = r.dataset.kind;
    r.querySelector(".asst-make").onclick = async () => {
      if (keys[kind] && !confirm(t("settings.asst.confirm_replace", { name: name(kind) }))) return;
      try {
        const s = await api(`/${kind}`, "POST");
        show(s);
        el("asst-made-what").textContent = t("settings.asst.made", { name: name(kind) });
        el("asst-token").value = s.token; el("asst-made").hidden = false; el("asst-token").select();
      } catch (e) { fail(e); }
    };
    r.querySelector(".asst-revoke").onclick = async () => {
      if (!confirm(t("settings.asst.confirm_revoke", { name: name(kind) }))) return;
      try {
        show(await api(`/${kind}`, "DELETE"));
        el("asst-made").hidden = true; el("asst-token").value = "";
        say(t("settings.asst.revoked", { name: name(kind) }));
      } catch (e) { fail(e); }
    };
  });
  el("asst-copy").onclick = async () => {
    try { await navigator.clipboard.writeText(el("asst-token").value); say(t("settings.cal.copied")); }
    catch { el("asst-token").select(); say(t("settings.cal.copy_fail")); }
  };

  // not the owner (403), no such route (the demo): no block at all
  api("").then((s) => { box.hidden = false; show(s); }).catch(() => { box.hidden = true; });
})();
