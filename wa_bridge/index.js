"use strict";

/**
 * Lightweight local WhatsApp Web QR Bridge for Quant Physics Alpha Lab (:8086).
 * Listens strictly on http://127.0.0.1:8096.
 * Zero message limits / zero rate caps — sends every update immediately.
 */

const http = require("http");
const fs = require("fs");
const path = require("path");
const pino = require("pino");
const QRCode = require("qrcode");
const {
  default: makeWASocket,
  DisconnectReason,
  fetchLatestBaileysVersion,
  useMultiFileAuthState,
} = require("@whiskeysockets/baileys");

const HOST = "127.0.0.1";
const PORT = Number(process.env.WA_BRIDGE_PORT || 8096);
const AUTH_DIR = path.join(__dirname, "auth_state");

let sock = null;
let connState = "DISCONNECTED"; // DISCONNECTED | CONNECTING | QR_READY | CONNECTED
let qrDataUrl = "";
let selfJid = "";
let selfNumber = "";
let lastError = "";
let sentCount = 0;
let groupsCache = [];
let reconnecting = false;

function extractInviteCode(raw) {
  if (!raw) return "";
  const txt = String(raw).trim();
  const m = txt.match(/chat\.whatsapp\.com\/([A-Za-z0-9_-]+)/i);
  if (m) return m[1];
  if (/^[A-Za-z0-9_-]{18,}$/.test(txt)) return txt;
  return "";
}

function normalizePhoneJid(raw) {
  const digits = String(raw || "").replace(/\D/g, "");
  return digits ? `${digits}@s.whatsapp.net` : "";
}

async function refreshGroups() {
  if (!sock || connState !== "CONNECTED") return [];
  try {
    const map = await sock.groupFetchAllParticipating();
    groupsCache = Object.values(map || {})
      .map((g) => ({
        id: g.id,
        subject: g.subject || g.id,
        participants: Array.isArray(g.participants) ? g.participants.length : 0,
      }))
      .sort((a, b) => a.subject.localeCompare(b.subject));
  } catch (err) {
    lastError = `Group list error: ${err.message || err}`;
  }
  return groupsCache;
}

async function startSocket() {
  if (reconnecting) return;
  reconnecting = true;
  connState = "CONNECTING";
  lastError = "";

  try {
    fs.mkdirSync(AUTH_DIR, { recursive: true });
    const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
    let version;
    try {
      const latest = await fetchLatestBaileysVersion();
      version = latest.version;
    } catch {
      version = undefined;
    }

    sock = makeWASocket({
      version,
      auth: state,
      logger: pino({ level: "silent" }),
      printQRInTerminal: false,
      markOnlineOnConnect: false,
      syncFullHistory: false,
    });

    sock.ev.on("creds.update", saveCreds);

    sock.ev.on("connection.update", async (update) => {
      const { connection, lastDisconnect, qr } = update;

      if (qr) {
        connState = "QR_READY";
        try {
          qrDataUrl = await QRCode.toDataURL(qr, { width: 280, margin: 2 });
        } catch (err) {
          lastError = `QR render error: ${err.message || err}`;
        }
      }

      if (connection === "open") {
        connState = "CONNECTED";
        qrDataUrl = "";
        lastError = "";
        const rawId = sock.user && sock.user.id ? sock.user.id : "";
        selfNumber = rawId.split(":")[0].split("@")[0];
        selfJid = selfNumber ? `${selfNumber}@s.whatsapp.net` : "";
        console.log(`[WA Bridge] Connected as ${selfJid}`);
        await refreshGroups();
      }

      if (connection === "close") {
        const statusCode =
          lastDisconnect && lastDisconnect.error && lastDisconnect.error.output
            ? lastDisconnect.error.output.statusCode
            : null;
        const loggedOut = statusCode === DisconnectReason.loggedOut;
        connState = "DISCONNECTED";
        qrDataUrl = "";
        selfJid = "";
        selfNumber = "";
        groupsCache = [];
        reconnecting = false;

        if (loggedOut) {
          lastError = "Logged out from WhatsApp — scan QR again";
          try {
            fs.rmSync(AUTH_DIR, { recursive: true, force: true });
          } catch {}
          setTimeout(startSocket, 1500);
        } else {
          lastError = `Disconnected (code ${statusCode || "unknown"}), reconnecting...`;
          setTimeout(startSocket, 3000);
        }
      }
    });
  } catch (err) {
    lastError = String(err.message || err);
    connState = "DISCONNECTED";
    reconnecting = false;
    setTimeout(startSocket, 5000);
    return;
  }

  reconnecting = false;
}

async function resolveTargetJid(targetType, targetValue) {
  if (!sock || connState !== "CONNECTED") {
    throw new Error("WhatsApp is not connected. Scan the QR code first.");
  }

  const tType = String(targetType || "self").toLowerCase();
  const val = String(targetValue || "").trim();

  if (tType === "self" || !val) {
    if (!selfJid) throw new Error("Self WhatsApp JID not available yet.");
    return selfJid;
  }

  if (tType === "group_jid" || val.endsWith("@g.us")) {
    return val;
  }

  if (tType === "group_invite" || /chat\.whatsapp\.com/i.test(val)) {
    const code = extractInviteCode(val);
    if (!code) throw new Error("Invalid WhatsApp group invite link.");
    const info = await sock.groupGetInviteInfo(code);
    const gid = info && info.id ? info.id : "";
    if (!gid) throw new Error("Could not resolve group ID from invite link.");
    return gid;
  }

  if (tType === "phone") {
    const jid = normalizePhoneJid(val);
    if (!jid) throw new Error("Invalid phone number.");
    return jid;
  }

  return selfJid;
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    let body = "";
    req.on("data", (chunk) => {
      body += chunk.toString("utf8");
      if (body.length > 2 * 1024 * 1024) {
        reject(new Error("Payload too large"));
      }
    });
    req.on("end", () => {
      if (!body) return resolve({});
      try {
        resolve(JSON.parse(body));
      } catch (err) {
        reject(err);
      }
    });
    req.on("error", reject);
  });
}

function sendJson(res, status, payload) {
  res.writeHead(status, { "Content-Type": "application/json; charset=utf-8" });
  res.end(JSON.stringify(payload));
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url || "/", `http://${HOST}:${PORT}`);

  try {
    if (req.method === "GET" && url.pathname === "/status") {
      if (url.searchParams.get("refresh_groups") === "1" && connState === "CONNECTED") {
        await refreshGroups();
      }
      return sendJson(res, 200, {
        ok: true,
        bridge_online: true,
        state: connState,
        connected: connState === "CONNECTED",
        qr_data_url: qrDataUrl,
        self_jid: selfJid,
        self_number: selfNumber,
        groups: groupsCache,
        sent_count: sentCount,
        last_error: lastError,
      });
    }

    if (req.method === "POST" && url.pathname === "/resolve-group") {
      const body = await readJsonBody(req);
      if (!sock || connState !== "CONNECTED") {
        return sendJson(res, 409, { ok: false, error: "Connect WhatsApp via QR first." });
      }
      const code = extractInviteCode(body.invite_link || "");
      if (!code) {
        return sendJson(res, 400, { ok: false, error: "Invalid WhatsApp group invite link." });
      }
      const info = await sock.groupGetInviteInfo(code);
      const gid = info && info.id ? info.id : "";
      const subject = info && info.subject ? info.subject : gid;
      // Ensure the linked account is in the group before sending
      const inList = groupsCache.some((g) => g.id === gid);
      if (!inList) {
        try {
          await sock.groupAcceptInvite(code);
        } catch {
          // Already joined or admin approval required
        }
        await refreshGroups();
      }
      return sendJson(res, 200, { ok: true, group_id: gid, subject });
    }

    if (req.method === "POST" && url.pathname === "/send") {
      const body = await readJsonBody(req);
      const message = String(body.message || "").trim();
      if (!message) {
        return sendJson(res, 400, { ok: false, error: "Empty message." });
      }
      const jid = await resolveTargetJid(body.target_type, body.target_value);
      await sock.sendMessage(jid, { text: message });
      sentCount += 1;
      return sendJson(res, 200, { ok: true, jid, sent_count: sentCount });
    }

    if (req.method === "POST" && url.pathname === "/logout") {
      if (sock) {
        try {
          await sock.logout();
        } catch {}
      }
      try {
        fs.rmSync(AUTH_DIR, { recursive: true, force: true });
      } catch {}
      connState = "DISCONNECTED";
      qrDataUrl = "";
      selfJid = "";
      selfNumber = "";
      groupsCache = [];
      setTimeout(startSocket, 1000);
      return sendJson(res, 200, { ok: true });
    }

    return sendJson(res, 404, { ok: false, error: "Not found" });
  } catch (err) {
    lastError = String(err.message || err);
    return sendJson(res, 500, { ok: false, error: lastError });
  }
});


// Keep bridge alive on transient Baileys/WhatsApp server retry errors (e.g. sendRetryRequest 400/500)
process.on("unhandledRejection", (err) => {
  const msg = String((err && (err.message || err.output?.payload?.message)) || err || "");
  lastError = `Ignored transient WA error: ${msg}`.slice(0, 220);
  console.warn("[WA Bridge] Ignored unhandledRejection:", msg);
});

process.on("uncaughtException", (err) => {
  const msg = String((err && err.message) || err || "");
  lastError = `Recovered exception: ${msg}`.slice(0, 220);
  console.warn("[WA Bridge] Recovered uncaughtException:", msg);
});

server.listen(PORT, HOST, () => {
  console.log(`[WA Bridge] Listening strictly on http://${HOST}:${PORT}`);
  startSocket();
});
