import { beforeEach, describe, expect, it } from "vitest";
import { compareSignalPriority, signalCategory, isTemperatureSignal, signalPriorityRank } from "../src/lib/format";
import {
  isLegacyDefaultOrder,
  legacyCompareSignalPriority,
  orderSignals,
  resolveOrder,
  saveSignalOrder,
} from "../src/lib/signal-order";
import { CATEGORY_TABS } from "../src/lib/signal-category";

// The live set Chronos (2x RTX 5090) reported on 2026-12-01.
const CHRONOS = [
  "gpu.0.core_temp_c", "gpu.0.mem_junction_temp_c", "gpu.0.power_w", "gpu.0.util_percent",
  "gpu.0.vram_used_percent", "gpu.1.core_temp_c", "gpu.1.mem_junction_temp_c", "gpu.1.power_w",
  "gpu.1.util_percent", "gpu.1.vram_used_percent", "system.commit_percent",
  "system.commit_percent_current_limit", "system.cpu_package_power_w", "system.cpu_package_temp_c",
  "system.cpu_used_percent", "system.hard_fault_rate", "system.page_fault_rate",
  "system.ram_used_percent", "system.swap_used_percent",
];

beforeEach(() => window.localStorage.clear());

describe("default order (user 2026-12-01: CPU temp and GPU utilization first)", () => {
  it("orders Chronos's signals as specified", () => {
    expect([...CHRONOS].sort(compareSignalPriority)).toEqual([
      "system.cpu_package_temp_c",
      "gpu.0.util_percent", "gpu.1.util_percent",
      "gpu.0.core_temp_c", "gpu.0.mem_junction_temp_c",
      "gpu.1.core_temp_c", "gpu.1.mem_junction_temp_c",
      "system.ram_used_percent", "system.commit_percent",
      "gpu.0.vram_used_percent", "gpu.1.vram_used_percent",
      "system.cpu_used_percent",
      "system.cpu_package_power_w", "gpu.0.power_w", "gpu.1.power_w",
      "system.commit_percent_current_limit", "system.hard_fault_rate", "system.page_fault_rate",
      "system.swap_used_percent",
    ]);
  });

  it("sorts cards numerically and keeps a Turing card's hot spot with its core", () => {
    const s = ["gpu.10.util_percent", "gpu.2.util_percent", "gpu.0.hotspot_temp_c", "gpu.0.core_temp_c"];
    expect(s.sort(compareSignalPriority)).toEqual([
      "gpu.2.util_percent", "gpu.10.util_percent", "gpu.0.core_temp_c", "gpu.0.hotspot_temp_c",
    ]);
  });
});

describe("category tabs follow the tile order", () => {
  it("each tab sits at the rank of its best signal", () => {
    const best = (id: string) => {
      const members = CHRONOS.filter((s) =>
        id === "temp" ? isTemperatureSignal(s) : signalCategory(s) === id);
      return Math.min(...members.map(signalPriorityRank));
    };
    const ids = CATEGORY_TABS.map((t) => t.id).filter((id) => id !== "all" && id !== "other");
    const ranks = ids.map(best);
    expect(ids).toEqual(["temp", "cpu", "gpu", "memory"]);
    expect([...ranks].sort((a, b) => a - b)).toEqual(ranks);
    expect(CATEGORY_TABS[0].id).toBe("all");
  });
});

describe("saved order vs new default", () => {
  it("no saved order -> new default", () => {
    expect(resolveOrder(CHRONOS, compareSignalPriority)[0]).toBe("system.cpu_package_temp_c");
  });

  it("a saved list that is just the OLD default is migrated to the new default (once)", () => {
    const old = [...CHRONOS].sort(legacyCompareSignalPriority);
    expect(old[0]).toBe("gpu.0.mem_junction_temp_c");
    expect(isLegacyDefaultOrder(old)).toBe(true);
    window.localStorage.setItem("atfield.signal_order", JSON.stringify(old));
    expect(resolveOrder(CHRONOS, compareSignalPriority)).toEqual([...CHRONOS].sort(compareSignalPriority));
    expect(window.localStorage.getItem("atfield.signal_order")).toBeNull();
  });

  it("an old-default list missing some signals still counts as uncustomised", () => {
    const old = [...CHRONOS].sort(legacyCompareSignalPriority).filter((s) => !s.startsWith("gpu.1"));
    window.localStorage.setItem("atfield.signal_order", JSON.stringify(old));
    expect(resolveOrder(CHRONOS, compareSignalPriority)[1]).toBe("gpu.0.util_percent");
  });

  it("a customised order is kept, and a newcomer slots in by the new priority", () => {
    const custom = ["system.ram_used_percent", "gpu.0.power_w", "system.cpu_package_temp_c", "gpu.0.core_temp_c"];
    window.localStorage.setItem("atfield.signal_order", JSON.stringify(custom));
    const live = [...custom, "gpu.0.util_percent", "system.swap_used_percent"];
    expect(resolveOrder(live, compareSignalPriority)).toEqual([
      // util ranks before the first saved tile it outranks (ram) -> goes in front of it
      "gpu.0.util_percent",
      "system.ram_used_percent", "gpu.0.power_w", "system.cpu_package_temp_c", "gpu.0.core_temp_c",
      "system.swap_used_percent", // ranks after everything -> end
    ]);
    expect(window.localStorage.getItem("atfield.signal_order")).not.toBeNull();
  });

  it("a list saved under the new default is never mistaken for the old one", () => {
    const looksOld = [...CHRONOS].sort(legacyCompareSignalPriority);
    saveSignalOrder(looksOld); // the user dragged it into that order on purpose
    expect(resolveOrder(CHRONOS, compareSignalPriority)).toEqual(looksOld);
  });

  it("saved signals that are not live are skipped, not shown", () => {
    expect(orderSignals(["a_temp_c"], ["gone", "a_temp_c", "x"], compareSignalPriority, true)).toEqual(["a_temp_c"]);
  });
});
