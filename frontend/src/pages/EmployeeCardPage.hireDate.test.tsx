import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import { setAccessToken } from "../app/auth";
import { setFetchHandler } from "../test-utils/fetchMock";
import {
  departmentResponse,
  balancesResponse,
  employeeResponse,
  leaveTypeBalanceResponse,
  meResponse,
} from "../test-utils/fixtures";
import { renderApp } from "../test-utils/renderApp";

const INITIAL = { on_date: "2026-06-10", quantity: "5.00" };
const CARD = {
  ...employeeResponse({ id: 2, full_name: "Петров Пётр Петрович", hire_date: "2026-03-01" }),
  initial_balance: INITIAL as typeof INITIAL | null,
  hire_date_lock: null as string | null,
};
const CHANGE = {
  as_of: "2026-11-16",
  before: "19.00",
  after: "16.67",
  has_initial_balance: true,
  has_adjustments: false,
};
const FIELD = "Начальный остаток на 10.06.2026";
const CHECK = "Проверьте начальный остаток и корректировки";

type Answer = { status: number; body: unknown };

/** Карточка и ответы на сохранение по порядку; возвращает тела отправленных `PUT`. */
async function openForm(card: typeof CARD, ...answers: Answer[]) {
  const sent: Record<string, unknown>[] = [];
  setAccessToken("token");
  setFetchHandler((method, pathname, init) => {
    if (method === "GET" && pathname === "/api/auth/me") {
      return { status: 200, body: meResponse({ role: "hr_admin" }) };
    }
    if (method === "GET" && pathname === "/api/departments") {
      return { status: 200, body: [departmentResponse({ id: 1 })] };
    }
    if (method === "GET" && pathname === "/api/employees") {
      return { status: 200, body: [card] };
    }
    if (method === "GET" && pathname === "/api/employees/2") {
      return { status: 200, body: card };
    }
    if (method === "PUT" && pathname === "/api/employees/2") {
      sent.push(JSON.parse(init.body as string) as Record<string, unknown>);
      return answers[Math.min(sent.length, answers.length) - 1] ?? null;
    }
    return null;
  });
  renderApp("/employees/2");
  const user = userEvent.setup();
  await screen.findByRole("heading", { name: card.full_name });
  const edit = async () => {
    await user.click(screen.getByRole("button", { name: "Редактировать" }));
    await screen.findByLabelText("Дата приёма");
  };
  await edit();
  return { sent, user, edit, save: () => user.click(screen.getByRole("button", { name: "Сохранить" })) };
}

function pickHireDate(value: string) {
  const input = screen.getByLabelText("Дата приёма");
  fireEvent.mouseDown(input);
  fireEvent.change(input, { target: { value } });
  fireEvent.keyDown(input, { key: "Enter", code: "Enter", keyCode: 13 });
}

const saved = (change: typeof CHANGE | null, hired = "2026-03-12"): Answer => ({
  status: 200,
  body: { ...CARD, hire_date: hired, balance_change: change },
});

describe("the initial balance with a new hire date (FR-EMP-001/10, T-M3-46)", () => {
  it("asks for it in an empty required field next to the current value, only when the date differs", async () => {
    const { sent, user, save } = await openForm(CARD, saved(CHANGE));
    expect(screen.queryByLabelText(FIELD)).not.toBeInTheDocument();

    pickHireDate("12.03.2026");
    const field = await screen.findByLabelText(FIELD);
    expect(field).toHaveValue("");
    expect(screen.getByText(/^Сейчас: 5\. /)).toBeInTheDocument();
    await save();
    expect(await screen.findByText("Введите начальный остаток")).toBeInTheDocument();
    expect(sent).toEqual([]);

    await user.type(field, "4,5");
    await save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ hire_date: "2026-03-12", initial_balance: "4.5" });
  });

  it("drops the field and the typed number when the date is put back", async () => {
    const { sent, user, save } = await openForm(CARD, saved(null, "2026-03-01"));
    pickHireDate("12.03.2026");
    await user.type(await screen.findByLabelText(FIELD), "4");

    pickHireDate("01.03.2026");
    await waitFor(() => expect(screen.queryByLabelText(FIELD)).not.toBeInTheDocument());
    pickHireDate("12.03.2026");
    expect(await screen.findByLabelText(FIELD)).toHaveValue("");
    pickHireDate("01.03.2026");
    await waitFor(() => expect(screen.queryByLabelText(FIELD)).not.toBeInTheDocument());
    await save();

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ hire_date: "2026-03-01", initial_balance: null });
  });

  it.each(["-1", "1,234", "100000", "пять"])("does not send %s", async (value) => {
    const { sent, user, save } = await openForm(CARD, saved(CHANGE));
    pickHireDate("12.03.2026");
    await user.type(await screen.findByLabelText(FIELD), value);
    await save();

    expect(await screen.findByText(/^Нужно число не меньше нуля/)).toBeInTheDocument();
    expect(sent).toEqual([]);
  });

  it("sends zero", async () => {
    const { sent, user, save } = await openForm(CARD, saved(CHANGE));
    pickHireDate("12.03.2026");
    await user.type(await screen.findByLabelText(FIELD), "0");
    await save();

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]?.initial_balance).toBe("0");
  });

  it("does not ask when the server sends no initial balance, and shows its refusal under the date", async () => {
    const refusal = "Это делает HR-администратор. Остальные поля можно менять.";
    const { sent, save } = await openForm(
      { ...CARD, initial_balance: null },
      { status: 403, body: { detail: `hire_date: ${refusal}` } },
    );
    pickHireDate("12.03.2026");
    await save();

    expect(await screen.findByText(refusal)).toBeInTheDocument();
    expect(screen.queryByLabelText(/^Начальный остаток/)).not.toBeInTheDocument();
    expect(sent[0]?.initial_balance).toBeNull();
  });

  it("puts the refusal of the server under the field", async () => {
    const { user, save } = await openForm(CARD, {
      status: 400,
      body: { detail: "initial_balance: Текст сервера." },
    });
    pickHireDate("12.03.2026");
    await user.type(await screen.findByLabelText(FIELD), "4");
    await save();

    const message = await screen.findByText("Текст сервера.");
    expect(message.closest(".ant-form-item")).toContainElement(screen.getByLabelText(FIELD));
  });

  it("shows the refusal above the buttons when the form has no such field", async () => {
    // Дату приёма тем временем сменил кто-то другой: для сервера она меняется, для формы нет.
    const { save } = await openForm(CARD, {
      status: 400,
      body: { detail: "initial_balance: Текст сервера." },
    });
    await save();

    expect((await screen.findByText("Текст сервера.")).closest(".ant-alert")).not.toBeNull();
  });
});

describe("the balance before and after a new hire date (FR-BAL-003/6, T-M3-46)", () => {
  async function saveWith(...changes: (typeof CHANGE | null)[]) {
    const form = await openForm({ ...CARD, initial_balance: null }, ...changes.map((c) => saved(c)));
    pickHireDate("12.03.2026");
    await form.save();
    await screen.findByRole("button", { name: "Редактировать" });
    return form;
  }

  it("shows both numbers and asks to check, and the strip closes", async () => {
    const { user } = await saveWith(CHANGE);

    const message = await screen.findByText("Остаток на 16.11.2026: был 19, стал 16,67");
    expect(screen.getByText(CHECK)).toBeInTheDocument();
    const strip = message.closest<HTMLElement>('[role="alert"]')!;
    await user.click(within(strip).getByRole("button"));
    await waitFor(() => expect(screen.queryByText(/^Остаток на/)).not.toBeInTheDocument());
  });

  it("asks to check when there are only adjustments: was 11.00 (C1)", async () => {
    await saveWith({
      ...CHANGE,
      before: "11.00",
      after: "29.67",
      has_initial_balance: false,
      has_adjustments: true,
    });

    expect(await screen.findByText("Остаток на 16.11.2026: был 11, стал 29,67")).toBeInTheDocument();
    expect(screen.getByText(CHECK)).toBeInTheDocument();
  });

  it("is shown when the number did not change, without asking to check anything", async () => {
    await saveWith({ ...CHANGE, after: "19.00", has_initial_balance: false });

    expect(await screen.findByText("Остаток на 16.11.2026: был 19, стал 19")).toBeInTheDocument();
    expect(screen.queryByText(CHECK)).not.toBeInTheDocument();
  });

  it("goes away with the next save that does not touch the hire date", async () => {
    const { edit, save } = await saveWith(CHANGE, null);
    await screen.findByText(/^Остаток на 16\.11\.2026/);
    await edit();
    await save();

    await waitFor(() => expect(screen.queryByText(/^Остаток на/)).not.toBeInTheDocument());
  });
});

describe("the balance shown before is not kept (ui.md §6, PR #223 review, finding 5)", () => {
  const LAST_DAY = "2026-10-26"; // день сессии: он же стоит в окне увольнения
  const balances = (total: string) =>
    balancesResponse([leaveTypeBalanceResponse({ total_balance: total, balance: total })], {
      as_of: LAST_DAY,
    });

  /** Первый ответ об остатке - 14,33, следующий придержан до `release`. */
  function mockHeldBalance(card: typeof CARD, action: string, answer: unknown) {
    let release = () => {};
    const held = new Promise<Answer>((resolve) => {
      release = () => resolve({ status: 200, body: balances("11.00") });
    });
    let asked = 0;
    setAccessToken("token");
    setFetchHandler((method, pathname) => {
      if (method === "GET" && pathname === "/api/auth/me") {
        return { status: 200, body: meResponse({ role: "hr_admin" }) };
      }
      if (method === "GET" && pathname === "/api/departments") {
        return { status: 200, body: [departmentResponse({ id: 1 })] };
      }
      if (method === "GET" && pathname === "/api/employees") {
        return { status: 200, body: [card] };
      }
      if (method === "GET" && pathname === "/api/employees/2") {
        return { status: 200, body: card };
      }
      if (method === "GET" && pathname === "/api/employees/2/balances") {
        asked += 1;
        return card.employment_status === "terminated" && asked === 1
          ? { status: 200, body: balances("14.33") }
          : held;
      }
      if (`${method} ${pathname}` === action) {
        return { status: 200, body: answer };
      }
      return null;
    });
    return { release };
  }

  it("after a save the block waits for the new answer instead of the old number", async () => {
    const card = {
      ...CARD,
      initial_balance: null,
      employment_status: "terminated" as const,
      termination_date: LAST_DAY,
    };
    const { release } = mockHeldBalance(card, "PUT /api/employees/2", {
      ...card,
      hire_date: "2026-03-12",
      balance_change: { ...CHANGE, as_of: LAST_DAY, before: "14.33", after: "11.00" },
    });
    renderApp("/employees/2");
    const user = userEvent.setup();
    expect((await screen.findAllByText(/^14,33 /)).length).toBeGreaterThan(0);
    await user.click(screen.getByRole("button", { name: "Редактировать" }));
    await user.click(await screen.findByRole("button", { name: "Сохранить" }));

    await screen.findByText("Остаток на 26.10.2026: был 14,33, стал 11");
    await screen.findByRole("region", { name: "Остаток отпуска на дату увольнения" });
    expect(screen.queryByText(/^14,33 /)).not.toBeInTheDocument();
    release();
    expect((await screen.findAllByText(/^11 /)).length).toBeGreaterThan(0);
  });

  it("after a dismissal the number seen earlier for the same day is not shown", async () => {
    const { release } = mockHeldBalance(CARD, "POST /api/employees/2/deactivate", {
      ...CARD,
      employment_status: "terminated",
      termination_date: LAST_DAY,
      events_after_termination: 0,
      absences_after_termination: [],
    });
    const { queryClient } = renderApp("/employees/2");
    const user = userEvent.setup();
    await screen.findByRole("heading", { name: CARD.full_name });
    queryClient.setQueryData(["balances", 2, LAST_DAY], balances("14.33"));
    await user.click(screen.getByRole("button", { name: "Деактивировать" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Деактивировать" }));

    await screen.findByRole("region", { name: "Остаток отпуска на дату увольнения" });
    expect(screen.queryByText(/^14,33 /)).not.toBeInTheDocument();
    release();
    expect((await screen.findAllByText(/^11 /)).length).toBeGreaterThan(0);
  });
});

describe("the hire date the server does not let change (FR-EMP-001/12, T-M3-47)", () => {
  const REASONS = {
    own_card: "Дату приёма в своей карточке меняет другой администратор",
    initial_balance:
      "Вместе с датой приёма заново вводят начальный остаток, у вас нет на это права",
  };

  it.each(Object.entries(REASONS))("%s: read-only with the reason, the rest is saved", async (lock, reason) => {
    const card = { ...CARD, initial_balance: null, hire_date_lock: lock };
    const { sent, user, save } = await openForm(card, {
      status: 200,
      body: { ...card, position: "Главный", balance_change: null },
    });

    expect(screen.getByLabelText("Дата приёма")).toBeDisabled();
    expect(screen.getByText(reason)).toBeInTheDocument();
    const position = screen.getByLabelText("Должность");
    await user.clear(position);
    await user.type(position, "Главный");
    await save();

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({
      hire_date: "2026-03-01",
      position: "Главный",
      initial_balance: null,
    });
    expect(await screen.findByText("Главный")).toBeInTheDocument();
  });

  it("no reason from the server: the field is open and there is no hint", async () => {
    await openForm(CARD);

    expect(screen.getByLabelText("Дата приёма")).toBeEnabled();
    for (const reason of Object.values(REASONS)) {
      expect(screen.queryByText(reason)).not.toBeInTheDocument();
    }
  });
});
