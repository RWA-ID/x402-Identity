"use client";

import { useEffect, useState } from "react";
import { useWatchContractEvent } from "wagmi";
import { mainnet } from "wagmi/chains";
import { ADDRESSES, REGISTRAR_ABI } from "@/lib/contracts";

export type LastMint = {
  parentNode: `0x${string}`;
  label: string;
  minter: `0x${string}`;
  blockNumber: bigint;
  timestamp: number | null;
};

/** Mint count + latest mint (workers/availability, /v1/mints). Absolute: the site is also served from IPFS. */
const MINTS_API = "https://api.x402id.dev/v1/mints";

export function useMintStats() {
  // Registrar lives on mainnet only — never follow the wallet's chain.
  const chainId = mainnet.id;
  const addr = ADDRESSES.mainnet.registrar;

  const [total, setTotal] = useState<number | null>(null);
  const [last, setLast] = useState<LastMint | null>(null);

  useEffect(() => {
    let cancelled = false;

    (async () => {
      try {
        // The mint history comes from the API's log index: asking an RPC for every mint since
        // the registrar was deployed is one eth_getLogs over ~2M blocks, and Alchemy caps
        // eth_getLogs at 10,000 blocks from 2027-02-01. New mints after this arrive live below.
        const res = await fetch(MINTS_API, { cache: "no-store" });
        if (!res.ok) return;
        const stats = (await res.json()) as {
          total: number;
          last: { parentNode: string; label: string; minter: string; blockNumber: string; timestamp: number | null } | null;
        };
        if (cancelled || typeof stats.total !== "number") return;
        setTotal(stats.total);
        if (!stats.last) return;
        setLast({
          parentNode: stats.last.parentNode as `0x${string}`,
          label: stats.last.label,
          minter: stats.last.minter as `0x${string}`,
          blockNumber: BigInt(stats.last.blockNumber),
          timestamp: stats.last.timestamp,
        });
      } catch {
        // network failure — leave nulls so UI shows placeholder
      }
    })();

    return () => {
      cancelled = true;
    };
  }, []);

  useWatchContractEvent({
    chainId,
    address: addr,
    abi: REGISTRAR_ABI,
    eventName: "SubnameMinted",
    onLogs(logs) {
      if (logs.length === 0) return;
      setTotal((prev) => (prev ?? 0) + logs.length);
      const newest = logs[logs.length - 1];
      setLast({
        parentNode: newest.args.parentNode as `0x${string}`,
        label: newest.args.label as string,
        minter: newest.args.minter as `0x${string}`,
        blockNumber: newest.blockNumber,
        timestamp: Date.now(),
      });
    },
  });

  return { total, last };
}
