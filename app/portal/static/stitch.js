const context = JSON.parse(document.getElementById("stitch-context").textContent);

function feedback(message, error = false) {
  let notice = document.querySelector("[data-stitch-feedback]");
  if (!notice) {
    notice = document.createElement("p");
    notice.dataset.stitchFeedback = "";
    document.querySelector("main").prepend(notice);
  }
  notice.textContent = message;
  notice.toggleAttribute("data-error", error);
  notice.setAttribute("role", error ? "alert" : "status");
}

function submitAction(action, values = {}) {
  const form = document.createElement("form");
  form.method = "post";
  form.action = action;
  for (const [name, value] of Object.entries({ csrf_token: context.csrf, ...values })) {
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = name;
    input.value = value;
    form.append(input);
  }
  document.body.append(form);
  form.submit();
}

let drainingTimer = null;

function updateTargetSwitchButton(accountId, labelText) {
  if (!accountId) return;
  const btn = document.querySelector(`[data-stitch-action="activate"][data-account-id="${accountId}"]`);
  if (!btn) return;
  if (!btn.dataset.originalLabel) btn.dataset.originalLabel = btn.textContent.trim();
  btn.textContent = labelText || btn.dataset.originalLabel;
}

function stopDrainingPoll() {
  if (drainingTimer) {
    clearTimeout(drainingTimer);
    drainingTimer = null;
  }
}

async function pollDrainingStatus() {
  stopDrainingPoll();
  if (!context.draining) return;
  if (document.hidden) return;
  try {
    const response = await fetch("/connections/google/accounts", { cache: "no-store", headers: { Accept: "application/json" } });
    if (response.status === 401) {
      feedback("Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.", true);
      return;
    }
    if (!response.ok) {
      drainingTimer = setTimeout(pollDrainingStatus, 3000);
      return;
    }
    const data = await response.json();
    context.selectionVersion = data.selection_version ?? context.selectionVersion;
    context.targetAccountId = data.target_account_id;
    context.draining = data.state === "draining";

    if (!context.draining) {
      location.reload();
      return;
    }

    const targetAcc = (data.accounts || []).find(a => String(a.id) === String(data.target_account_id));
    const targetLabel = targetAcc?.email || `tài khoản #${data.target_account_id}`;
    const blockers = data.blockers || [];

    if (data.can_switch || blockers.length === 0) {
      updateTargetSwitchButton(data.target_account_id, "Xác nhận chuyển ngay");
      feedback(`Các tác vụ đã hoàn tất! Bấm "Xác nhận chuyển ngay" để chuyển sang ${targetLabel}.`);
      return;
    }

    const reason = blockers.map(item => item.description || item.reference_id).filter(Boolean).join("; ");
    updateTargetSwitchButton(data.target_account_id, "Đang chờ tác vụ...");
    feedback(`Đang chờ hoàn tất ${blockers.length} tác vụ trước khi chuyển sang ${targetLabel}: ${reason} (tự động cập nhật...)`);
    drainingTimer = setTimeout(pollDrainingStatus, 2500);
  } catch {
    drainingTimer = setTimeout(pollDrainingStatus, 3500);
  }
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && context.draining && !drainingTimer) {
    pollDrainingStatus();
  }
});

async function switchGoogleAccount(button) {
  if (button.disabled) return;
  const accountId = button.dataset.accountId;
  const step = context.draining && String(context.targetAccountId) === accountId ? "confirm" : "activate";
  button.disabled = true;
  try {
    const response = await fetch("/connections/google/accounts/" + accountId + "/" + step + "?current_version=" + context.selectionVersion, {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded", "X-CSRF-Token": context.csrf },
      body: new URLSearchParams({ csrf_token: context.csrf }),
    });
    if (response.status === 401) throw new Error("Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.");
    const result = await response.json();
    if (!response.ok) {
      const detail = result.detail;
      const reason = (detail?.blockers || []).map(item => item.description || item.reference_id).filter(Boolean).join(", ");
      if (detail?.code === "ACCOUNT_BUSY") {
        pollDrainingStatus();
      }
      throw new Error((typeof detail === "string" ? detail : detail?.message || "Không thể chuyển tài khoản Google.") + (reason ? " " + reason : ""));
    }
    if (result.status === "switched" || result.status === "already_active") {
      stopDrainingPoll();
      location.reload();
      return;
    }
    if (result.status === "busy" || result.status === "ready_to_switch") {
      context.draining = true;
      context.targetAccountId = result.target_account_id;
      context.selectionVersion = result.selection_version;
      const reason = (result.blockers || []).map(item => item.description || item.reference_id).filter(Boolean).join(", ");
      if (result.status === "busy") {
        updateTargetSwitchButton(result.target_account_id, "Đang chờ tác vụ...");
        feedback("Chưa đổi tài khoản vì tài khoản hiện tại còn tác vụ đang xử lý: " + reason + " — hệ thống đang tự động theo dõi và sẽ báo ngay khi xong.");
        drainingTimer = setTimeout(pollDrainingStatus, 2500);
      } else {
        stopDrainingPoll();
        updateTargetSwitchButton(result.target_account_id, "Xác nhận chuyển ngay");
        feedback('Tài khoản đã sẵn sàng. Bấm "Xác nhận chuyển ngay" để hoàn tất chuyển.');
      }
      return;
    }
    throw new Error("Gateway chưa xác nhận chuyển tài khoản. Vui lòng tải lại trang.");
  } catch (error) {
    feedback(error instanceof Error ? error.message : "Không thể kết nối Gateway.", true);
  } finally {
    button.disabled = false;
  }
}

const themeSwitch = document.querySelector("[data-stitch-theme-switch]");

function applyTheme(theme) {
  document.documentElement.dataset.stitchTheme = theme;
  document.documentElement.style.colorScheme = theme;
  themeSwitch.setAttribute("aria-checked", String(theme === "dark"));
  const loginForm = document.getElementById("odooLoginForm");
  if (loginForm) loginForm.action = "/auth/login?theme=" + theme;
  renderWorkspaceApps(theme === "dark");
}
applyTheme(document.documentElement.dataset.stitchTheme);
themeSwitch.addEventListener("click", () => {
  const theme = themeSwitch.getAttribute("aria-checked") === "true" ? "light" : "dark";
  applyTheme(theme);
  try { localStorage.setItem("gateway_theme", theme); } catch {}
  const url = new URL(location.href);
  url.searchParams.set("theme", theme);
  history.replaceState(null, "", url);
});

const password = document.getElementById("odoo_password");
document.getElementById("togglePasswordBtn")?.addEventListener("click", event => {
  const reveal = password.type === "password";
  password.type = reveal ? "text" : "password";
  document.getElementById("pwdToggleIcon").textContent = reveal ? "visibility_off" : "visibility";
  event.currentTarget.setAttribute("aria-pressed", String(reveal));
  event.currentTarget.setAttribute("aria-label", reveal ? "Ẩn mật khẩu" : "Hiện mật khẩu");
});
document.getElementById("odooLoginForm")?.addEventListener("submit", () => {
  document.getElementById("btnLabel").textContent = "Đang xác thực…";
  document.getElementById("btnIcon").classList.add("hidden");
  document.getElementById("btnSpinner").classList.remove("hidden");
  document.getElementById("submitBtn").disabled = true;
});

const search = document.querySelector("[data-stitch-search]");
function filterAccounts() {
  const query = search.value.trim().toLowerCase();
  for (const row of document.querySelectorAll("[data-stitch-accounts] > [data-account-email]")) {
    row.hidden = !row.dataset.accountEmail.toLowerCase().includes(query);
  }
}
search?.addEventListener("input", filterAccounts);
document.querySelector("[data-stitch-search-button]")?.addEventListener("click", filterAccounts);

for (const button of document.querySelectorAll('[data-stitch-action="activate"]')) {
  if (button.dataset.accountStatus !== "connected") {
    button.dataset.stitchAction = "reconnect";
    button.textContent = "Cần kết nối lại";
    button.title = "Tài khoản Google cần được kết nối lại";
    button.setAttribute("aria-label", "Kết nối lại " + button.dataset.accountEmail);
  }
}
function renderWorkspaceApps(isDarkTheme) {
  for (const app of document.querySelectorAll("[data-stitch-app]")) {
    const name = app.dataset.stitchApp;
    const enabled = Boolean(context.workspaceApps[name]);
    app.dataset.enabled = String(enabled);
    app.setAttribute("aria-label", name + (enabled ? " · Đã cấp quyền" : " · Chưa cấp quyền"));

    const label = app.querySelector("span.truncate");
    const dot = app.lastElementChild;
    const iconBox = app.firstElementChild?.firstElementChild;
    const icon = iconBox?.querySelector(".material-symbols-outlined");

    if (enabled) {
      app.classList.remove("border-dashed", "opacity-75", "opacity-70", "opacity-60", "bg-slate-50", "bg-slate-50/60");
      app.style.borderStyle = "solid";
      app.style.opacity = "1";
      app.style.backgroundColor = isDarkTheme ? "#051424" : "#ffffff";
      app.style.borderColor = isDarkTheme ? "#1c2d42" : "#e2e8f0";
      if (label) {
        label.classList.remove("text-slate-500", "text-slate-400", "text-slate-600");
        label.style.color = isDarkTheme ? "#e2e8f0" : "#1e293b";
      }
      if (dot) {
        dot.classList.remove("bg-slate-300", "bg-slate-600");
        dot.style.backgroundColor = isDarkTheme ? "#2dd4bf" : "#10b981";
        dot.style.boxShadow = isDarkTheme ? "0 0 8px #2dd4bf" : "0 1px 2px rgba(0, 0, 0, 0.05)";
        dot.title = "Đã kết nối";
      }
      if (name === "calendar" && iconBox && icon) {
        iconBox.classList.remove("bg-slate-100", "bg-[#0d1c2d]");
        iconBox.style.backgroundColor = isDarkTheme ? "rgba(59, 130, 246, 0.16)" : "#eff6ff";
        icon.classList.remove("text-slate-400", "text-slate-500");
        icon.style.color = isDarkTheme ? "#60a5fa" : "#2563eb";
      }
    } else {
      app.classList.add("border-dashed");
      app.style.borderStyle = "dashed";
      app.style.opacity = "0.75";
      app.style.backgroundColor = isDarkTheme ? "#051424" : "#f8fafc";
      app.style.borderColor = isDarkTheme ? "#1c2d42" : "#cbd5e1";
      if (label) {
        label.style.color = isDarkTheme ? "#94a3b8" : "#64748b";
      }
      if (dot) {
        dot.classList.remove("bg-teal-500", "bg-emerald-500", "shadow-sm", "bg-[#2dd4bf]", "shadow-[0_0_8px_#2dd4bf]");
        dot.style.backgroundColor = isDarkTheme ? "#475569" : "#cbd5e1";
        dot.style.boxShadow = "none";
        dot.title = "Chưa kết nối";
      }
      if (name === "calendar" && iconBox && icon) {
        iconBox.style.backgroundColor = isDarkTheme ? "#0d1c2d" : "#f1f5f9";
        icon.style.color = "#94a3b8";
      }
    }
  }
}
if (context.error && !document.getElementById("odooLoginForm")) feedback(context.error, true);
if (context.draining) {
  feedback("Đang kiểm tra trạng thái tác vụ chờ chuyển tài khoản...");
  pollDrainingStatus();
}

let telegramBusy = false;
let telegramTimer;
let telegramDeadline = 0;
let telegramVerifyButton = null;
let telegramVerifyLink = null;
let telegramNeedsRefresh = false;

function restoreTelegramVerifyButton() {
  if (telegramVerifyLink && telegramVerifyButton) {
    telegramVerifyLink.replaceWith(telegramVerifyButton);
    telegramVerifyLink = null;
  }
}

async function checkTelegramStatus() {
  const response = await fetch("/connections/telegram/verification-status", { cache: "no-store" });
  if (response.status === 401) {
    return "unauthorized";
  }
  if (response.ok) {
    const status = await response.json();
    if (status.linked && status.revision !== context.telegramRevision) {
      location.reload();
      return "linked";
    }
  }
  return "pending";
}

async function refreshExpiredTelegramQr() {
  clearTimeout(telegramTimer);
  telegramNeedsRefresh = false;
  if (document.hidden) {
    telegramNeedsRefresh = true;
    return;
  }
  try {
    const state = await checkTelegramStatus();
    if (state === "unauthorized") {
      restoreTelegramVerifyButton();
      feedback("Phiên Odoo đã hết hạn. Vui lòng đăng nhập lại.", true);
      return;
    }
    if (state === "linked") return;
  } catch {
    // Attempt issuing a fresh QR; verifyTelegram restores the manual button if still offline.
  }
  await verifyTelegram(telegramVerifyButton, { silent: false, autoRefresh: true });
}

async function pollTelegram() {
  if (Date.now() >= telegramDeadline) {
    await refreshExpiredTelegramQr();
    return;
  }
  try {
    const state = await checkTelegramStatus();
    if (state === "unauthorized") {
      restoreTelegramVerifyButton();
      feedback("Phiên Odoo đã hết hạn. Vui lòng đăng nhập lại.", true);
      return;
    }
    if (state === "linked") return;
  } catch {
    // Retry transient failures while the issued verification link is valid.
  }
  telegramTimer = setTimeout(pollTelegram, 2000);
}

async function verifyTelegram(button, { silent = false, autoRefresh = false } = {}) {
  if (telegramBusy) return;
  if (!context.telegramConfigured) {
    if (!silent) feedback("Gateway cần được cấu hình xác minh Telegram để tạo mã QR.", true);
    return;
  }
  telegramBusy = true;
  clearTimeout(telegramTimer);
  telegramNeedsRefresh = false;
  if (button) {
    telegramVerifyButton = button;
    if (button.isConnected) button.setAttribute("aria-busy", "true");
  }
  if (telegramVerifyLink?.isConnected) {
    telegramVerifyLink.setAttribute("aria-busy", "true");
  }
  try {
    const response = await fetch("/connections/telegram/verify", {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "X-CSRF-Token": context.csrf,
      },
      body: new URLSearchParams({ csrf_token: context.csrf }),
      redirect: "error",
      cache: "no-store",
    });
    if (response.status === 401 || response.status === 403) {
      throw new Error("Phiên Odoo đã hết hạn. Vui lòng đăng nhập lại.");
    }
    if (!response.ok) {
      throw new Error(
        autoRefresh
          ? "Mã QR đã hết hạn và không tự làm mới được. Hãy bấm để tạo lại."
          : "Không tạo được mã QR. Vui lòng thử lại."
      );
    }
    const data = await response.json();
    const url = new URL(data.link_url);
    const expiresAt = Date.parse(data.expires_at);
    if (url.protocol !== "https:" || !Number.isFinite(expiresAt) ||
        !data.qr_code_data_uri?.startsWith("data:image/png;base64,")) {
      throw new Error("Mã xác minh trả về không hợp lệ.");
    }
    const placeholder = document.querySelector("[data-stitch-qr]");
    if (placeholder) {
      const image = document.createElement("img");
      image.src = data.qr_code_data_uri;
      image.alt = "Mã QR xác minh tài khoản Telegram";
      image.className = typeof placeholder.className === "string"
        ? placeholder.className
        : (placeholder.className.baseVal || "w-32 h-32 object-contain");
      image.setAttribute("data-stitch-qr", "");
      placeholder.replaceWith(image);
    }
    const activeTarget = telegramVerifyLink?.isConnected
      ? telegramVerifyLink
      : (button?.isConnected ? button : null);
    if (activeTarget) {
      const link = document.createElement("a");
      link.className = (button || activeTarget).className;
      const palette = (button || activeTarget).dataset.stitchPalette;
      if (palette) link.dataset.stitchPalette = palette;
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener";
      link.textContent = "Mở Telegram để xác minh";
      activeTarget.replaceWith(link);
      telegramVerifyLink = link;
    }
    const refreshMarginMs = Math.min(10000, Math.max(0, (expiresAt - Date.now()) / 5));
    telegramDeadline = Math.max(Date.now() + 2000, expiresAt - refreshMarginMs);
    telegramTimer = setTimeout(pollTelegram, 2000);
    if (!silent) {
      feedback(
        autoRefresh
          ? "Mã QR đã được tự động làm mới. Quét mã QR hoặc mở Telegram để xác minh."
          : "Quét mã QR hoặc mở Telegram để xác minh tài khoản."
      );
    }
  } catch (error) {
    if (autoRefresh) restoreTelegramVerifyButton();
    if (!silent) feedback(error.message, true);
  } finally {
    telegramBusy = false;
    if (button) button.removeAttribute("aria-busy");
    if (telegramVerifyLink) telegramVerifyLink.removeAttribute("aria-busy");
  }
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !telegramBusy &&
      (telegramNeedsRefresh || (telegramDeadline > 0 && Date.now() >= telegramDeadline))) {
    refreshExpiredTelegramQr();
  }
});

// Automatically load the real Telegram verification QR code on dashboard open
const initialQr = document.querySelector("[data-stitch-qr]");
const initialVerifyBtn = document.querySelector('[data-stitch-action="verify-telegram"]');
if (initialVerifyBtn && context.telegramLinked && context.telegramState !== "verified") {
  const label = initialVerifyBtn.querySelector("span:last-child");
  if (label) label.textContent = "Liên kết lại Telegram";
}
if (initialQr && context.telegramConfigured && !context.telegramLinked && !context.error) {
  verifyTelegram(initialVerifyBtn, { silent: true });
}

document.addEventListener("click", async event => {
  const button = event.target.closest("[data-stitch-action]");
  if (!button) return;
  event.preventDefault();
  const action = button.dataset.stitchAction;
  if (action === "logout") submitAction("/auth/logout");
  if (action === "add") submitAction("/connections/google/start", { mode: "add" });
  if (action === "reconnect") {
    submitAction("/connections/google/start", { mode: "reconnect", account_id: button.dataset.accountId });
  }
  if (action === "activate") {
    await switchGoogleAccount(button);
  }
  if (action === "delete" && window.confirm(`Xóa tài khoản Google ${button.dataset.accountEmail}?`)) {
    if (button.disabled) return;
    button.disabled = true;
    try {
      const response = await fetch(`/connections/google/accounts/${button.dataset.accountId}/delete`, {
        method: "POST",
        headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded", "X-CSRF-Token": context.csrf },
        body: new URLSearchParams({ csrf_token: context.csrf }),
      });
      if (response.status === 401) throw new Error("Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.");
      const result = await response.json();
      if (!response.ok || result.status !== "success") {
        const detail = result.detail;
        throw new Error(typeof detail === "string" ? detail : detail?.message || "Không thể xóa tài khoản Google. Vui lòng thử lại.");
      }
      location.reload();
    } catch (error) {
      feedback(error instanceof Error ? error.message : "Không thể kết nối Gateway.", true);
    } finally {
      button.disabled = false;
    }
  }
  if (action === "disconnect-telegram" && window.confirm("Ngắt kết nối Telegram?")) {
    submitAction("/connections/telegram/disconnect");
  }
  if (action === "verify-telegram") verifyTelegram(button);
});
