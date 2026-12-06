#!/usr/bin/env node
/**
 * x402-payee check <url> [--name <ens-name>] [--method GET] [--rpc <url>] [--json]
 *
 * Fetches a paid URL without paying, decodes its 402 challenge and verifies the
 * payee-name extension against the origin that was actually contacted.
 *
 * Exit codes: 0 every offer bound, 1 at least one offer not bound,
 * 2 inconclusive (a read failed; not a failed check), 3 nothing to check
 * (usage error, no 402, or no payee-name declared).
 */
import { createPublicClient, fallback, http, type PublicClient } from "viem";
import { mainnet } from "viem/chains";
import { EXTENSION_KEY, verifyPayee, type PaymentRequiredLike, type PayeeVerdict } from "./verify.js";
import { viemReader } from "./reader.js";

const USAGE = `Usage: x402-payee check <url> [options]

Fetches <url> without paying, reads its 402 challenge and checks that the
payee-name it declares lists this origin and every payTo.

Options:
  --name <name>     Check as if the 402 declared this name (preview before you ship)
  --method <verb>   HTTP method for the unpaid request (default GET)
  --rpc <url>       Ethereum mainnet RPC (default: public endpoints)
  --json            Print the verdicts as JSON
  -h, --help        Show this help

Exit codes: 0 bound, 1 not bound, 2 inconclusive, 3 nothing to check.`;

const DEFAULT_RPCS = ["https://gateway.tenderly.co/public/mainnet", "https://eth.api.onfinality.io/public"];

class Exit extends Error {
  constructor(readonly code: number, message: string) {
    super(message);
  }
}

function parseArgs(argv: string[]) {
  const opts: { url?: string; name?: string; method: string; rpc?: string; json: boolean } = { method: "GET", json: false };
  const rest = [...argv];
  const value = (flag: string) => {
    const v = rest.shift();
    if (!v || v.startsWith("--")) throw new Exit(3, `${flag} needs a value\n\n${USAGE}`);
    return v;
  };
  if (rest[0] === "check") rest.shift();
  while (rest.length) {
    const a = rest.shift()!;
    if (a === "-h" || a === "--help") throw new Exit(0, USAGE);
    else if (a === "--name") opts.name = value(a);
    else if (a === "--method") opts.method = value(a).toUpperCase();
    else if (a === "--rpc") opts.rpc = value(a);
    else if (a === "--json") opts.json = true;
    else if (a.startsWith("-")) throw new Exit(3, `Unknown option ${a}\n\n${USAGE}`);
    else if (!opts.url) opts.url = a;
    else throw new Exit(3, `Unexpected argument ${a}\n\n${USAGE}`);
  }
  if (!opts.url) throw new Exit(3, USAGE);
  return opts as typeof opts & { url: string };
}

async function readChallenge(url: string, method: string): Promise<{ pr: PaymentRequiredLike; origin: string }> {
  let target: URL;
  try {
    target = new URL(url);
  } catch {
    throw new Exit(3, `Not a URL: ${url}`);
  }
  // No redirects: the origin checked must be the one the client contacted.
  const res = await fetch(target, { method, redirect: "manual" }).catch((err: Error) => {
    throw new Exit(3, `Could not reach ${target.origin}: ${err.message}`);
  });
  if (res.status >= 300 && res.status < 400) {
    throw new Exit(3, `${target.origin} redirected (${res.status}) to ${res.headers.get("location")}. Check the URL it redirects to.`);
  }
  if (res.status !== 402) throw new Exit(3, `Expected 402 Payment Required, got ${res.status}.`);

  const header = res.headers.get("payment-required");
  let pr: unknown;
  if (header) {
    try {
      pr = JSON.parse(Buffer.from(header, "base64").toString("utf8"));
    } catch {
      throw new Exit(3, "The PAYMENT-REQUIRED header is not base64 JSON.");
    }
  } else {
    pr = await res.json().catch(() => null);
  }
  const accepts = (pr as { accepts?: unknown } | null)?.accepts;
  if (!Array.isArray(accepts) || !accepts.every((a) => typeof a?.payTo === "string" && typeof a?.network === "string")) {
    throw new Exit(3, "The 402 has no x402 v2 challenge (accepts with network and payTo).");
  }
  return { pr: pr as PaymentRequiredLike, origin: target.origin };
}

function line(pr: PaymentRequiredLike, v: PayeeVerdict): string {
  const a = pr.accepts[v.accepts_index]!;
  const mark = v.verdict === true ? "PASS" : v.verdict === false ? "FAIL" : "????";
  let s = `${mark}  ${a.network}  ${a.payTo}  ${v.reason}`;
  if (v.detail) s += `\n      ${v.detail.field}: expected ${v.detail.expected}, got ${v.detail.got}`;
  return s;
}

async function main(): Promise<number> {
  const opts = parseArgs(process.argv.slice(2));
  const { pr, origin } = await readChallenge(opts.url, opts.method);

  if (opts.name) pr.extensions = { ...pr.extensions, [EXTENSION_KEY]: { info: { name: opts.name } } };
  const declared = (pr.extensions?.[EXTENSION_KEY] as { info?: { name?: unknown } } | undefined)?.info?.name;

  const client = createPublicClient({
    chain: mainnet,
    transport: opts.rpc ? http(opts.rpc) : fallback(DEFAULT_RPCS.map((u) => http(u))),
  }) as PublicClient;
  const verdicts = await verifyPayee(pr, origin, viemReader(client));

  if (opts.json) {
    console.log(JSON.stringify({ origin, name: declared ?? null, preview: Boolean(opts.name), verdicts }, null, 2));
  } else if (verdicts) {
    console.log(`${origin} -> ${String(declared)}${opts.name ? " (preview: --name, not declared by the 402)" : ""}`);
    for (const v of verdicts) console.log(line(pr, v));
    if (typeof declared === "string" && !declared.endsWith(".eth")) {
      console.log("Only .eth names are checked here. For .asi names use @asi-names/payee.");
    }
  }
  if (!verdicts) {
    if (!opts.json) console.log(`${origin} answers 402 but declares no ${EXTENSION_KEY} extension. Add --name <name> to preview.`);
    return 3;
  }
  if (verdicts.some((v) => v.verdict === false)) return 1;
  if (verdicts.some((v) => v.verdict === "inconclusive")) return 2;
  return 0;
}

main().then(
  (code) => process.exit(code),
  (err) => {
    if (err instanceof Exit) {
      (err.code === 0 ? console.log : console.error)(err.message);
      process.exit(err.code);
    }
    console.error(err);
    process.exit(2);
  },
);
