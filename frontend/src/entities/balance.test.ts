import { describe, expect, it } from "vitest";

import {
  type EntryType,
  type Unit,
  entryTypeLabel,
  formatAmount,
  formatQuantity,
  lateEventsWarning,
  historyRows,
  unitLabel,
} from "./balance";
import { accrualYearResponse, balanceEntryResponse, leaveTypeBalanceResponse } from "../test-utils/fixtures";

describe("balance display helpers (FR-BAL-002)", () => {
  it("formats the server's decimal string without any arithmetic", () => {
    expect(formatQuantity("18.67")).toBe("18,67");
    expect(formatQuantity("28.00")).toBe("28");
    expect(formatQuantity("-3.50")).toBe("-3,5");
    expect(formatQuantity("0.00")).toBe("0");
    expect(formatQuantity("-0.00")).toBe("0");
    expect(formatQuantity("12")).toBe("12");
  });

  it("puts an explicit plus on positive quantities only when asked", () => {
    expect(formatQuantity("2.33", { signed: true })).toBe("+2,33");
    expect(formatQuantity("-2.33", { signed: true })).toBe("-2,33");
    expect(formatQuantity("0.00", { signed: true })).toBe("0");
    expect(formatQuantity("2.33")).toBe("2,33");
  });

  it("takes the unit label from one place and shows an unknown unit as it came", () => {
    expect(unitLabel("working_days")).toBe("раб. дн.");
    expect(unitLabel("calendar_days")).toBe("кал. дн.");
    expect(unitLabel("hours")).toBe("ч");
    // Значение вне союза (рассинхрон версий бэкенда и фронтенда) в тип не вписывается: `as` нужен
    // ровно здесь, чтобы смоделировать ответ в обход схемы.
    expect(unitLabel("weeks" as Unit)).toBe("weeks");
    expect(formatAmount("8.00", "hours")).toBe("8 ч");
  });

  it("shows an unknown entry type as it came", () => {
    expect(entryTypeLabel("accrual")).toBe("Начисление");
    // Значение вне союза (рассинхрон версий бэкенда и фронтенда) в тип не вписывается: `as` нужен
    // ровно здесь, чтобы смоделировать ответ в обход схемы.
    expect(entryTypeLabel("something_new" as EntryType)).toBe("something_new");
  });
});

describe("history rows (T-M2-30, ui.md §6)", () => {
  it("puts the newest first and does not change the order of the response it was given", () => {
    const balance = leaveTypeBalanceResponse({
      history: [
        balanceEntryResponse({ id: 1, entry_date: "2026-01-05" }),
        balanceEntryResponse({ id: 2, entry_date: "2026-05-02" }),
      ],
      accrual_years: [accrualYearResponse({ last_accrual_date: "2026-03-01" })],
    });

    expect(historyRows(balance).map((row) => row.entry_date)).toEqual([
      "2026-05-02",
      "2026-03-01",
      "2026-01-05",
    ]);
    expect(balance.history.map((entry) => entry.id)).toEqual([1, 2]); // вход не переставлен
  });

  it("on the same date puts the later written event first and the folded accruals below events", () => {
    const rows = historyRows(
      leaveTypeBalanceResponse({
        history: [
          balanceEntryResponse({ id: 7, entry_date: "2026-10-24" }),
          balanceEntryResponse({ id: 9, entry_date: "2026-10-24" }),
        ],
        accrual_years: [accrualYearResponse({ last_accrual_date: "2026-10-24" })],
      }),
    );

    expect(rows.map((row) => row.key)).toEqual(["event-9", "event-7", "accrual-year-2026-03-10"]);
  });

  it("puts the later working year first when two folded rows have the same date", () => {
    // СИНТЕТИЧЕСКИЙ случай: ответ сервера такого не даёт (даты шагов одного сотрудника
    // различны, `last_accrual_date` разных рабочих годов не совпадает). Проверяется само правило
    // разрыва, а не поведение API: результат не должен зависеть от порядка во входе.
    const years = [
      accrualYearResponse({ working_year_start: "2025-03-10", last_accrual_date: "2026-02-10" }),
      accrualYearResponse({ working_year_start: "2026-03-10", last_accrual_date: "2026-02-10" }),
    ];

    const forward = historyRows(leaveTypeBalanceResponse({ history: [], accrual_years: years }));
    const backward = historyRows(
      leaveTypeBalanceResponse({ history: [], accrual_years: [...years].reverse() }),
    );

    expect(forward.map((row) => row.key)).toEqual(["accrual-year-2026-03-10", "accrual-year-2025-03-10"]);
    expect(backward.map((row) => row.key)).toEqual(forward.map((row) => row.key));
  });

  it("carries the server's sum of a folded year as it came, without adding anything", () => {
    const rows = historyRows(
      leaveTypeBalanceResponse({
        history: [],
        accrual_years: [
          accrualYearResponse({ working_year_start: "2025-03-10", accrued: "27.96" }),
          accrualYearResponse({ working_year_start: "2026-03-10", accrued: "18.67" }),
        ],
      }),
    );

    expect(rows.map((row) => row.quantity).sort()).toEqual(["18.67", "27.96"]);
    expect(rows.every((row) => row.folded && row.id === null && row.actor_name === null)).toBe(true);
  });
});

describe("late events warning (FR-EMP-004/11)", () => {
  it.each([
    [1, "1 событие журнала (не считая автоматического начисления, списаний и возвратов по заявкам) с датой позже даты увольнения не входит в остаток на дату увольнения"],
    [2, "2 события журнала (не считая автоматического начисления, списаний и возвратов по заявкам) с датой позже даты увольнения не входят в остаток на дату увольнения"],
    [5, "5 событий журнала (не считая автоматического начисления, списаний и возвратов по заявкам) с датой позже даты увольнения не входят в остаток на дату увольнения"],
    [11, "11 событий журнала (не считая автоматического начисления, списаний и возвратов по заявкам) с датой позже даты увольнения не входят в остаток на дату увольнения"],
    [12, "12 событий журнала (не считая автоматического начисления, списаний и возвратов по заявкам) с датой позже даты увольнения не входят в остаток на дату увольнения"],
    [21, "21 событие журнала (не считая автоматического начисления, списаний и возвратов по заявкам) с датой позже даты увольнения не входит в остаток на дату увольнения"],
    [22, "22 события журнала (не считая автоматического начисления, списаний и возвратов по заявкам) с датой позже даты увольнения не входят в остаток на дату увольнения"],
  ])("names %i events with the right word forms", (count, expected) => {
    expect(lateEventsWarning(count)).toBe(expected);
  });

  it("gives no warning for zero or a missing number, and never calls the balance fixed", () => {
    expect(lateEventsWarning(0)).toBeNull();
    expect(lateEventsWarning(undefined)).toBeNull();
    expect(lateEventsWarning(3)).not.toMatch(/зафиксирован/);
    // строка не обещает больше, чем считает сервер: исключение названо в самом тексте
    expect(lateEventsWarning(3)).toMatch(/не считая автоматического начисления/);
  });
});
