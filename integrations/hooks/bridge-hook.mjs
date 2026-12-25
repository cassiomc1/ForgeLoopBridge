#!/usr/bin/env node
import fs from "node:fs";
import { handleHookEvent, resolveSignalUrl, saveState, statePathFor } from "./core.mjs";

function parseArgs(argv) {
  const out = {
    host: "claude",
    saveUrl: null,
    saveSecret: null,
    sessionId: null,
    saveRequested: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--host" && argv[i + 1]) {
      out.host = argv[++i].toLowerCase();
    } else if (arg === "--session" && argv[i + 1]) {
      out.sessionId = argv[++i];
    } else if (arg === "--save") {
      out.saveRequested = true;
      if (argv[i + 1] && !argv[i + 1].startsWith("--")) {
        out.saveUrl = argv[++i];
      }
      if (argv[i + 1] && !argv[i + 1].startsWith("--")) {
        out.saveSecret = argv[++i];
      }
    }
  }
  return out;
}

function readStdinSyncSafe() {
  try {
    return fs.readFileSync(0, "utf8");
  } catch {
    return "";
  }
}

function formatHostReply(host, eventName, reply) {
  if (!reply || (!reply.context && !reply.continueWith)) {
    return null;
  }

  if (reply.continueWith) {
    if (host === "cursor") {
      return { followup_message: reply.continueWith };
    }
    return {
      decision: "block",
      reason: reply.continueWith,
    };
  }

  if (reply.context) {
    if (host === "cursor") {
      return { additional_context: reply.context };
    }
    if (host === "gemini") {
      return {
        hookSpecificOutput: {
          hookEventName: eventName || "AfterTool",
          additionalContext: reply.context,
        },
      };
    }
    return {
      hookSpecificOutput: {
        hookEventName: eventName || "PostToolUse",
        additionalContext: reply.context,
      },
    };
  }
  return null;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.saveRequested) {
    const baseUrl = process.env.BRIDGE_URL || "http://localhost:8000";
    const secret = args.saveSecret || process.env.BRIDGE_SIGNAL_SECRET || "";
    if (!args.saveUrl || !secret || !resolveSignalUrl(args.saveUrl, baseUrl)) {
      process.stderr.write(
        "Usage: bridge-hook.mjs --save <signal_url> [<secret>] (or set BRIDGE_SIGNAL_SECRET)\n"
      );
      process.exit(1);
    }
    const stateFile = statePathFor(args.sessionId || "default");
    saveState(stateFile, {
      url: args.saveUrl,
      secret,
      baseUrl,
      continuations: 0,
      backoffUntil: 0,
    });
    process.stdout.write(JSON.stringify({ saved: true, path: stateFile }) + "\n");
    return;
  }

  const rawStdin = readStdinSyncSafe().trim();
  let event = {};
  if (rawStdin) {
    try {
      event = JSON.parse(rawStdin);
    } catch {
      process.exit(0);
    }
  }

  const eventName = event.hookEventName || event.hook_event_name || "";
  const deps = args.sessionId ? { sessionId: args.sessionId } : {};
  const reply = await handleHookEvent(event, deps);
  const formatted = formatHostReply(args.host, eventName, reply);
  if (formatted) {
    process.stdout.write(JSON.stringify(formatted) + "\n");
  }
}

main().catch(() => {
  process.exit(0);
});
