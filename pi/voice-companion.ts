/**
 * SVC — pi-side voice bridge extension (file-drop protocol).
 *
 * Runs INSIDE the pi TUI. Bridges the file-drop dir between the SVC companion
 * (Python, owns mic/ASR/TTS/playback) and the pi agent loop:
 *
 *   in.json    companion -> pi   {seq, text, ts}   (atomic write: temp+rename)
 *   in.ack     pi -> companion   {seq, pid}        (claim: first session wins)
 *   out.json   pi -> companion   {seq, text, ts}   (last assistant reply, TTS)
 *   abort.json companion -> pi   {seq, ts}         (pi deletes after consuming)
 *
 * Multi-session safety: when a new in.json arrives, this session claims the
 * seq by writing in.ack {seq, pid} FIRST (sync, before acting). A seq already
 * claimed by ANY pid (us or another) is ignored (idempotent). First-poller-
 * wins, recorded, no double-delivery. (An SAH bridge running against the same
 * dir follows the identical claim protocol.)
 *
 * The extension OWNS the pi agent-loop handles:
 *   - steer  -> pi.sendUserMessage(text, ...)  (inject ASR transcript)
 *   - abort  -> ctx.abort()                    (stop-agent key; via abort.json)
 *   - emits last assistant text -> out.json    (TTS trigger for companion)
 *
 * This extension does NOT do audio. It only bridges text <-> agent loop.
 */

import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

// ------------------------------------------------------------------ paths
// The drop dir, resolved in order:
//  1. env SVC_VOICE_DIR (explicit override)
//  2. the per-user pointer file the companion (re)writes on every start -
//     win: %APPDATA%\svc\bridge.json, linux: ~/.config/svc/bridge.json.
//     This is how a long-lived pi process (started without any SVC env vars)
//     finds the dir: the companion is the source of truth and self-heals the
//     pointer if the clone moves.
//  3. the per-user default dir (both sides compute it identically)
function pointerPath(): string {
	if (process.platform === "win32")
		return path.join(
			process.env.APPDATA ?? path.join(os.homedir(), "AppData", "Roaming"),
			"svc", "bridge.json");
	return path.join(process.env.HOME ?? os.homedir(), ".config", "svc", "bridge.json");
}
function readPointer(): string | null {
	try {
		const j = JSON.parse(fs.readFileSync(pointerPath(), "utf8"));
		return typeof j.drop_dir === "string" && j.drop_dir ? j.drop_dir : null;
	} catch {
		return null;
	}
}
function defaultDir(): string {
	if (process.platform === "win32")
		return path.join(
			process.env.LOCALAPPDATA ?? path.join(os.homedir(), "AppData", "Local"),
			"svc-voice");
	return path.join(process.env.HOME ?? os.homedir(), ".local", "share", "svc-voice");
}
const DIR = process.env.SVC_VOICE_DIR ?? readPointer() ?? defaultDir();
const IN_PATH = path.join(DIR, "in.json");
const ACK_PATH = path.join(DIR, "in.ack");
const OUT_PATH = path.join(DIR, "out.json");
const ABORT_PATH = path.join(DIR, "abort.json");
const DIAG_LOG = process.env.SVC_DIAG_LOG ?? path.join(DIR, "diag.log");

function diag(tag: string, data?: unknown) {
	try {
		fs.mkdirSync(DIR, { recursive: true });
		const line = `[${new Date().toISOString()}] [pid=${process.pid}] ${tag}${data !== undefined ? " " + JSON.stringify(data) : ""}\n`;
		fs.appendFileSync(DIAG_LOG, line);
	} catch {
		/* ignore */
	}
}

function readJson(p: string): any {
	try {
		const s = fs.readFileSync(p, "utf8");
		if (!s.trim()) return null;
		return JSON.parse(s);
	} catch {
		return null;
	}
}

function writeAtomic(p: string, obj: unknown) {
	const tmp = p + ".tmp." + process.pid + "." + Date.now();
	fs.writeFileSync(tmp, JSON.stringify(obj));
	fs.renameSync(tmp, p);
}

// ------------------------------------------------------------------ state
let ctxRef: ExtensionContext | undefined;
let lastAssistantText = "";
// The extension can be (re)loaded multiple times within one pi process when the
// session is replaced/reloaded. The `pi` object captured at the FIRST load goes
// stale, but each new load gets a fresh `pi`. Store the LATEST `pi` so the
// polling loop (started once) always calls sendUserMessage on the current one.
// Keep ALL instances: some pi hosts load an extension twice (two runtimes,
// only one bound to the agent core). On send, try each until one works.
let piRef: ExtensionAPI | undefined;
const piInstances: ExtensionAPI[] = [];
let _loadCount = 0;
const myPid = process.pid;

function isAssistantWithText(m: any): boolean {
	if (!m || m.role !== "assistant") return false;
	if (typeof m.content === "string") return m.content.trim().length > 0;
	if (Array.isArray(m.content))
		return m.content.some((c: any) => c && c.type === "text" && (c.text ?? "").trim());
	return false;
}
function extractAssistantText(m: any): string {
	if (typeof m.content === "string") return m.content;
	if (Array.isArray(m.content))
		return m.content.filter((c: any) => c?.type === "text").map((c: any) => c.text).join("");
	return "";
}

export default function (pi: ExtensionAPI) {
	if (!piInstances.includes(pi)) piInstances.push(pi);
	piRef = pi; // freshest pi (this load) is primary; handles session replacement
	try {
		fs.mkdirSync(DIR, { recursive: true });
		for (const f of fs.readdirSync(DIR)) {
			if (f.startsWith("in.ack.tmp.")) fs.unlinkSync(path.join(DIR, f));
		}
		diag("EXT_LOADED", { dir: DIR, pid: myPid, load: ++_loadCount });
	} catch (e) {
		diag("DIR_MKFAIL", { err: String(e) });
	}

	// ---------------------------------------------------------------- agent events
	pi.on("session_start", (_e, ctx) => {
		ctxRef = ctx as ExtensionContext;
		diag("SESSION_START");
	});

	pi.on("agent_start", (_e, ctx) => {
		ctxRef = ctx as ExtensionContext; // freshest ctx for abort() during the run
		lastAssistantText = ""; // a new run supersedes the previous reply
	});

	pi.on("agent_end", (event, ctx) => {
		ctxRef = ctx as ExtensionContext;
		const msgs = (event as any).messages ?? [];
		// Scope to the CURRENT turn: only assistant messages after the most
		// recent user message. Otherwise in a long session we could TTS a stale
		// reply from earlier.
		const lastUserIdx = [...msgs].map((m: any) => m?.role).lastIndexOf("user");
		const currentTurn = lastUserIdx >= 0 ? msgs.slice(lastUserIdx + 1) : msgs;
		const lastAssistant = [...currentTurn].reverse().find(isAssistantWithText);
		if (lastAssistant) lastAssistantText = extractAssistantText(lastAssistant);
	});

	// agent_settled: the stable "done" point. Write the reply for TTS.
	pi.on("agent_settled", () => {
		const text = lastAssistantText.trim();
		lastAssistantText = "";
		if (!text) return;
		try {
			const seq = Date.now();
			writeAtomic(OUT_PATH, { seq, text, ts: new Date().toISOString() });
			diag("OUT_WRITTEN", { seq, len: text.length });
		} catch (e) {
			diag("OUT_FAIL", { err: String(e) });
		}
	});

	// ---------------------------------------------------------------- steer + abort
	function handleSteer(seq: number, rawText: string) {
		const ack = readJson(ACK_PATH);
		if (ack && ack.seq === seq) return; // already claimed (by us or another agent)
		let claimed = true;
		try {
			writeAtomic(ACK_PATH, { seq, pid: myPid, ts: new Date().toISOString() });
		} catch (e) {
			diag("ACK_CLAIM_FAIL", { seq, err: String(e) });
			claimed = false;
		}
		if (!claimed) return;
		const text = rawText.trim();
		if (!text) return;
		diag("STEER_CLAIMED", { seq, text: text.slice(0, 120) });
		// Defer to setImmediate (sendUserMessage works reliably off the raw tick).
		setImmediate(() => {
			let idle = true;
			try { idle = ctxRef ? ctxRef.isIdle() : true; } catch { idle = true; }
			const candidates = [piRef, ...piInstances.filter(p => p !== piRef)].filter(Boolean) as ExtensionAPI[];
			const attempt = (idx: number, retries: number) => {
				if (idx >= candidates.length) {
					if (retries > 0) {
						diag("STEER_RETRY_ALL", { seq, retries: retries - 1 });
						setTimeout(() => attempt(0, retries - 1), 500);
						return;
					}
					diag("STEER_SEND_FAIL", { seq, idle, err: "all pi instances failed", tried: candidates.length });
					try { fs.unlinkSync(ACK_PATH); } catch { /* ignore */ }
					return;
				}
				try {
					candidates[idx].sendUserMessage(text, idle ? undefined : { deliverAs: "steer" });
					diag("STEER_SENT", { seq, idle, piIdx: idx, retries });
				} catch (e) {
					const msg = String(e);
					if (/not initialized|during extension loading/i.test(msg)) {
						attempt(idx + 1, retries); // unbound runtime; try the next
						return;
					}
					if (idx + 1 < candidates.length) attempt(idx + 1, retries);
					else {
						diag("STEER_SEND_FAIL", { seq, idle, err: msg });
						try { fs.unlinkSync(ACK_PATH); } catch { /* ignore */ }
						if (/stale|session replacement|reload/i.test(msg))
							diag("STEER_CTX_STALE", { hint: "full pi restart needed (exit, not /reload)" });
					}
				}
			};
			attempt(0, 3);
		});
	}

	function handleAbort(seq: number) {
		try { fs.unlinkSync(ABORT_PATH); } catch { /* already gone */ }
		if (ctxRef) {
			try {
				ctxRef.abort();
				diag("ABORT_SENT", { seq });
			} catch (e) {
				diag("ABORT_FAIL", { err: String(e) });
			}
		} else {
			diag("ABORT_NO_CTX", { seq });
		}
	}

	// ---------------------------------------------------------------- polling loop
	let started = false;
	function startPolling() {
		if (started) return;
		started = true;
		setInterval(tick, 300);
		diag("POLL_STARTED");
	}

	function tick() {
		// 1) in.json: companion -> pi (steer). Gate on piRef (set on every load).
		const inc = readJson(IN_PATH);
		if (inc && typeof inc.seq === "number" && typeof inc.text === "string") {
			if (piRef) handleSteer(inc.seq, inc.text);
		}
		// 2) abort.json: companion -> pi (abort the agent). ALWAYS checked.
		const ab = readJson(ABORT_PATH);
		if (ab && typeof ab.seq === "number") handleAbort(ab.seq);
	}

	pi.registerCommand("voice", {
		description: "SVC voice bridge status (dir, pid, client file states).",
		handler: async (_args, ctx) => {
			ctxRef = ctx as ExtensionContext;
			startPolling();
			const inc = readJson(IN_PATH);
			const ack = readJson(ACK_PATH);
			ctx.ui.notify(
				`[svc] dir=${DIR}\n[svc] pid=${myPid}\n[svc] in=${inc ? `seq=${inc.seq}` : "none"}\n[svc] ack=${ack ? `seq=${ack.seq} pid=${ack.pid}` : "none"}`,
				"info",
			);
		},
	});

	setTimeout(startPolling, 0);
}
