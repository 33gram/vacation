import { QueryClient, QueryClientProvider, focusManager, onlineManager } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { setAccessToken } from "../app/auth";
import { SessionProvider } from "../app/SessionContext";
import { setFetchHandler } from "../test-utils/fetchMock";
import {
  accrualYearResponse,
  balanceEntryResponse,
  balancesResponse,
  leaveTypeBalanceResponse,
  meResponse,
} from "../test-utils/fixtures";
import { renderApp } from "../test-utils/renderApp";
import { MyLeavePage } from "./MyLeavePage";

const EMPLOYEE_ID = 7;

type Reply = { status: number; body?: unknown };

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

/** Моки `/me` и остатка; `onBalances` отвечает на каждый `GET .../balances` и считает их. */
function mockBackend(
  me: Parameters<typeof meResponse>[0],
  onBalances: (asOf: string | null) => Reply | Promise<Reply> = () => ({
    status: 200,
    body: balancesResponse(),
  }),
) {
  // `asOf` - параметр `as_of` каждого запроса остатка в порядке отправки (`null` - не отправлен).
  const calls = { balances: 0, asOf: [] as (string | null)[] };
  setAccessToken("token");
  setFetchHandler((method, pathname, _init, search) => {
    if (method === "GET" && pathname === "/api/auth/me") {
      return { status: 200, body: meResponse({ employee_id: EMPLOYEE_ID, ...me }) };
    }
    // Считаются обращения к остатку ЛЮБОГО сотрудника (в том числе `/api/employees/null/...`,
    // который ушёл бы без карточки), а не только своего.
    if (method === "GET" && /^\/api\/employees\/[^/]+\/balances$/.test(pathname)) {
      calls.balances += 1;
      calls.asOf.push(search.get("as_of"));
      return onBalances(search.get("as_of"));
    }
    return null;
  });
  return calls;
}

/** Детерминированное «больше запросов не будет»: ни один запрос не в полёте, включая паузы
 * между автоповторами. Запрос, который вызвало действие теста (монтирование, фокус, сеть,
 * нажатие), начинается СИНХРОННО внутри этого действия, поэтому после возврата из него он уже
 * виден в `isFetching()`; ожидание его конца заменяет ожидание «на всякий случай» по таймеру,
 * которое на медленном раннере могло бы пройти на сломанном коде. */
async function settled(queryClient: QueryClient) {
  await waitFor(() => expect(queryClient.isFetching()).toBe(0));
}

/** Страница НАПРЯМУЮ, без маршрутизатора приложения и без `RoleGuard`: нужна там, где проверяется
 * сама страница и хук запроса (перерисовка родителем, размонтирование, учётная запись без
 * карточки), а не защита маршрута. */
function renderPage(
  me: Parameters<typeof meResponse>[0],
  { queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } }) } = {},
) {
  const Harness = ({ tick }: { tick: number }) => (
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <SessionProvider value={meResponse({ employee_id: EMPLOYEE_ID, ...me })}>
          <span data-testid="tick">{tick}</span>
          <MyLeavePage />
        </SessionProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const result = render(<Harness tick={1} />);
  return {
    queryClient,
    unmount: result.unmount,
    rerenderParent: (tick: number) => result.rerender(<Harness tick={tick} />),
  };
}

describe("my leave (T-M2-13, FR-BAL-002)", () => {
  it("FR-BAL-002/1: shows per leave type the balance of the current working year, its bounds, the total over all years and the event history", async () => {
    // Числа НЕ сходятся арифметически (итог не равен сумме событий): страница обязана
    // показать то, что прислал сервер, а не пересчитать.
    mockBackend(
      { role: "employee" },
      () => ({
        status: 200,
        body: balancesResponse([
          leaveTypeBalanceResponse({
            name: "Ежегодный оплачиваемый отпуск",
            balance: "18.67",
            total_balance: "46.50",
            history: [
              balanceEntryResponse({
                id: 2,
                entry_type: "manual_adjustment",
                quantity: "-3.50",
                entry_date: "2026-05-02",
                reason: "Ошибочное начисление",
                actor_name: "Иванова Анна",
              }),
            ],
            accrual_years: [accrualYearResponse({ accrued: "28.00", last_accrual_date: "2026-03-10" })],
          }),
        ]),
      }),
    );

    renderApp("/my-leave");

    const card = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
    expect(within(card).getByText("18,67 кал. дн.")).toBeInTheDocument();
    expect(within(card).getByText("46,5 кал. дн.")).toBeInTheDocument();
    expect(within(card).getByText("10.03.2026 — 09.03.2027")).toBeInTheDocument();
    expect(screen.getByText("Остаток на 26.10.2026")).toBeInTheDocument();
    // История: дата, тип, количество со знаком, причина, подпись автора - как пришли.
    const rows = within(card).getAllByRole("row");
    const adjustment = rows.find((row) => within(row).queryByText("Корректировка HR"));
    expect(adjustment).toBeDefined();
    expect(within(adjustment!).getByText("02.05.2026")).toBeInTheDocument();
    expect(within(adjustment!).getByText("-3,5 кал. дн.")).toBeInTheDocument();
    expect(within(adjustment!).getByText("Ошибочное начисление")).toBeInTheDocument();
    expect(within(adjustment!).getByText("Иванова Анна")).toBeInTheDocument();
    const accrual = rows.find((row) => within(row).queryByText("Начисление"));
    expect(within(accrual!).getByText("+28 кал. дн.")).toBeInTheDocument();
  });

  it("names the charge and the return of a leave with its dates (T-M3-34, FR-BAL-005)", async () => {
    mockBackend({ role: "employee" }, () => ({
      status: 200,
      body: balancesResponse([
        leaveTypeBalanceResponse({
          history: [
            balanceEntryResponse({
              id: 3,
              entry_type: "usage",
              quantity: "-14.00",
              reason: "Согласовано отсутствие 01.12.2026 - 14.12.2026",
            }),
            balanceEntryResponse({
              id: 4,
              entry_type: "usage_reversal",
              quantity: "14.00",
              reason: "Согласован перенос отсутствия 01.12.2026 - 14.12.2026",
            }),
          ],
        }),
      ]),
    }));
    renderApp("/my-leave");

    const charge = (await screen.findByText("Списание по заявке")).closest("tr")!;
    expect(charge).toHaveTextContent("-14 кал. дн.");
    expect(charge).toHaveTextContent("Согласовано отсутствие 01.12.2026 - 14.12.2026");
    const returned = screen.getByText("Возврат дней").closest("tr")!;
    expect(returned).toHaveTextContent("+14 кал. дн.");
    expect(returned).toHaveTextContent("Согласован перенос отсутствия 01.12.2026 - 14.12.2026");
  });

  it("the forecast says that approved leaves are already subtracted (T-M3-34)", async () => {
    mockBackend({ role: "employee" }, () => ({
      status: 200,
      body: balancesResponse(undefined, { is_forecast: true }),
    }));
    renderApp("/my-leave");

    const caption = await screen.findByText(/согласованные отпуска из остатка уже вычтены/);
    expect(caption).toHaveTextContent("дни заявок на согласовании показаны отдельно");
  });

  describe("history: newest first, accruals folded per working year (T-M2-30, ui.md §6)", () => {
    function history(balance: Parameters<typeof leaveTypeBalanceResponse>[0]) {
      mockBackend({ role: "employee" }, () => ({
        status: 200,
        body: balancesResponse([leaveTypeBalanceResponse(balance)]),
      }));
    }

    function bodyRows(card: HTMLElement) {
      // Строки данных таблицы (без заголовка и служебной строки замера антда).
      return Array.from(card.querySelectorAll<HTMLElement>("tbody .ant-table-row"));
    }

    it("shows the accruals of a working year as ONE row with the server's sum and the last accrual date", async () => {
      history({
        history: [],
        accrual_years: [
          accrualYearResponse({
            working_year_start: "2026-03-10",
            working_year_end: "2027-03-10",
            accrued: "18.67",
            last_accrual_date: "2026-10-24",
          }),
        ],
      });

      renderApp("/my-leave");

      const card = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      const rows = bodyRows(card);
      expect(rows).toHaveLength(1);
      expect(within(rows[0]).getByText("24.10.2026")).toBeInTheDocument(); // дата - из ответа
      expect(within(rows[0]).getByText("Начисление")).toBeInTheDocument();
      expect(within(rows[0]).getByText("+18,67 кал. дн.")).toBeInTheDocument();
      expect(
        within(rows[0]).getByText("Начислено за рабочий год 10.03.2026 — 10.03.2027"),
      ).toBeInTheDocument();
    });

    it("the first row is the NEWEST event, whatever the order the server sent", async () => {
      history({
        history: [
          balanceEntryResponse({ id: 1, entry_type: "initial_import", entry_date: "2025-04-01" }),
          balanceEntryResponse({ id: 2, entry_type: "manual_adjustment", entry_date: "2026-05-02" }),
          balanceEntryResponse({ id: 3, entry_type: "recalculation", entry_date: "2026-08-01" }),
        ],
        accrual_years: [
          accrualYearResponse({ working_year_start: "2025-03-10", last_accrual_date: "2026-02-10" }),
          accrualYearResponse({ working_year_start: "2026-03-10", last_accrual_date: "2026-10-24" }),
        ],
      });

      renderApp("/my-leave");

      const card = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      const dates = bodyRows(card).map((row) => row.querySelector("td")?.textContent);
      expect(dates).toEqual(["24.10.2026", "01.08.2026", "02.05.2026", "10.02.2026", "01.04.2025"]);
    });

    it("keeps the other event types as their own rows with the reason and the author", async () => {
      history({
        history: [
          balanceEntryResponse({
            id: 4,
            entry_type: "recalculation",
            quantity: "-10.00",
            entry_date: "2026-08-01",
            reason: "Пересчёт при изменении даты приёма",
            actor_name: "Иванова Анна",
          }),
        ],
        accrual_years: [accrualYearResponse({ last_accrual_date: "2026-10-24" })],
      });

      renderApp("/my-leave");

      const card = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      const rows = bodyRows(card);
      expect(rows).toHaveLength(2);
      expect(within(rows[1]).getByText("Пересчёт")).toBeInTheDocument();
      expect(within(rows[1]).getByText("-10 кал. дн.")).toBeInTheDocument();
      expect(within(rows[1]).getByText("Пересчёт при изменении даты приёма")).toBeInTheDocument();
      expect(within(rows[1]).getByText("Иванова Анна")).toBeInTheDocument();
    });

    it("an empty history says so", async () => {
      history({ history: [], accrual_years: [] });

      renderApp("/my-leave");

      const card = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      expect(within(card).getByText("Событий пока нет")).toBeInTheDocument();
    });

    it("does not add anything up: the folded sum and the totals are shown as the server sent them", async () => {
      // Числа нарочно НЕ сходятся: два года по 28 и 18,67, а итог сервера - 99. Клиент,
      // сложивший годы, показал бы 46,67; показано должно быть присланное.
      history({
        balance: "18.67",
        total_balance: "99.00",
        history: [],
        accrual_years: [
          accrualYearResponse({
            working_year_start: "2025-03-10",
            accrued: "28.00",
            last_accrual_date: "2026-02-10",
          }),
          accrualYearResponse({
            working_year_start: "2026-03-10",
            accrued: "18.67",
            last_accrual_date: "2026-10-24",
          }),
        ],
      });

      renderApp("/my-leave");

      const card = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      expect(within(card).getByText("99 кал. дн.")).toBeInTheDocument();
      expect(within(card).getByText("+28 кал. дн.")).toBeInTheDocument();
      expect(within(card).getByText("+18,67 кал. дн.")).toBeInTheDocument();
      expect(within(card).queryByText(/46,67/)).not.toBeInTheDocument();
    });
  });

  it("takes the unit of each leave type from the response, never a hardcoded word", async () => {
    mockBackend({ role: "employee" }, () => ({
      status: 200,
      body: balancesResponse([
        leaveTypeBalanceResponse({
          leave_type_id: 1,
          name: "Ежегодный оплачиваемый отпуск",
          unit: "calendar_days",
          balance: "10.00",
          total_balance: "10.00",
          history: [],
        }),
        leaveTypeBalanceResponse({
          leave_type_id: 2,
          name: "Отгул",
          unit: "hours",
          balance: "16.00",
          total_balance: "16.00",
          history: [],
          accrual_years: [accrualYearResponse({ accrued: "8.00" })],
        }),
        leaveTypeBalanceResponse({
          leave_type_id: 3,
          name: "Дополнительный отпуск",
          unit: "working_days",
          balance: "2.00",
          total_balance: "2.00",
          history: [],
        }),
      ]),
    }));

    renderApp("/my-leave");

    const hours = await screen.findByLabelText("Отгул");
    expect(within(hours).getAllByText("16 ч")).toHaveLength(2);
    expect(within(hours).getByText("+8 ч")).toBeInTheDocument();
    expect(within(hours).queryByText(/дн\./)).not.toBeInTheDocument();
    expect(
      within(screen.getByLabelText("Ежегодный оплачиваемый отпуск")).getAllByText("10 кал. дн."),
    ).toHaveLength(2);
    expect(
      within(screen.getByLabelText("Дополнительный отпуск")).getAllByText("2 раб. дн."),
    ).toHaveLength(2);
  });

  describe("states (ui.md §4)", () => {
    it("loading: a skeleton of rows, not a spinner", async () => {
      const gate = deferred<Reply>();
      mockBackend({ role: "employee" }, () => gate.promise);

      const { container } = renderApp("/my-leave");

      // T-M2-31: шапка с выбором даты видна и во время загрузки - при смене даты каркас
      // заменяет блоки, а элемент остаётся на месте (до этого заголовок прятался). Ждём САМУ
      // страницу: каркас оболочки (`/me`) был раньше и тоже `.ant-skeleton`.
      expect(await screen.findByText("Мой отпуск", { selector: "h3" })).toBeInTheDocument();
      expect(screen.getByLabelText("Остаток на дату")).toBeInTheDocument();
      expect(container.querySelector("[data-skeleton-block]")).not.toBeNull();
      expect(container.querySelector(".ant-spin")).toBeNull();
      expect(screen.queryByLabelText("Ежегодный оплачиваемый отпуск")).not.toBeInTheDocument();

      await act(async () => {
        gate.resolve({ status: 200, body: balancesResponse() });
      });
      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      expect(container.querySelector(".ant-skeleton")).toBeNull();
    });

    it("empty: no leave types with a balance", async () => {
      mockBackend({ role: "employee" }, () => ({ status: 200, body: balancesResponse([]) }));

      renderApp("/my-leave");

      expect(await screen.findByText("Остатков пока нет")).toBeInTheDocument();
    });

    it("error: a retry button, and no technical details", async () => {
      let attempt = 0;
      mockBackend({ role: "employee" }, () => {
        attempt += 1;
        return attempt === 1
          ? { status: 500, body: { detail: "Internal secret trace" } }
          : { status: 200, body: balancesResponse() };
      });

      renderApp("/my-leave");

      expect(await screen.findByText("Не удалось загрузить данные")).toBeInTheDocument();
      expect(screen.queryByText(/secret trace/)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Повторить" }));
      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
    });

    it("no access: the server's text, and the button leads to the role's start page", async () => {
      // Администратор С карточкой: «Мой отпуск» ему доступен, стартовая страница - другая,
      // поэтому переход по кнопке отличим от перезагрузки той же страницы.
      mockBackend({ role: "system_admin" }, () => ({
        status: 403,
        body: { detail: "Недостаточно прав для просмотра остатка сотрудника" },
      }));

      const { router } = renderApp("/my-leave");

      expect(
        await screen.findByText("Недостаточно прав для просмотра остатка сотрудника"),
      ).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "На доступную страницу" }));
      await waitFor(() => expect(router.state.location.pathname).toBe("/admin/ldap-settings"));
    });
  });

  describe("requests: this GET writes to the journal (T-M2-19), so they are counted", () => {
    it("sends exactly ONE request for a mount, and none for a parent re-render, focus or reconnect", async () => {
      const calls = mockBackend({ role: "employee" });
      const page = renderPage({ role: "employee" });
      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

      // Перерисовка РОДИТЕЛЕМ без размонтирования страницы - на живой странице случается чаще всего.
      page.rerenderParent(2);
      page.rerenderParent(3);
      expect(screen.getByTestId("tick")).toHaveTextContent("3");
      // Возврат на вкладку и возврат сети.
      await act(async () => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
        onlineManager.setOnline(false);
        onlineManager.setOnline(true);
      });
      await settled(page.queryClient);

      expect(calls.balances).toBe(1);
    });

    it("leaving the page and coming back is a NEW mount: a second request (harmless, T-M2-19)", async () => {
      // Это не дефект, а названное свойство: повторное начисление ничего не пишет (проверено
      // backend-тестами `accrue_leave`), второй ответ только обновляет показанное.
      const calls = mockBackend({ role: "employee" });
      const first = renderPage({ role: "employee" });
      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      expect(calls.balances).toBe(1);

      first.unmount();
      renderPage({ role: "employee" }, { queryClient: first.queryClient });

      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      await settled(first.queryClient);
      expect(calls.balances).toBe(2);
    });

    it("sends NO request without an employee card, even with the route guard out of the way", async () => {
      const calls = mockBackend({ role: "hr_admin", employee_id: null });

      const page = renderPage({ role: "hr_admin", employee_id: null });
      await screen.findByText("Доступ запрещён. Обратитесь к HR-администратору.");
      // Запрос, не отключённый хуком, начался бы при монтировании и был бы в полёте здесь.
      await settled(page.queryClient);

      expect(calls.balances).toBe(0);
    });

    it("sends ONE request for a mount in React's development double mount (StrictMode)", async () => {
      const calls = mockBackend({ role: "employee" });

      const { queryClient } = renderApp("/my-leave", { strictMode: true });
      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      await settled(queryClient);

      expect(calls.balances).toBe(1);
    });

    it("does not repeat a failed request by itself: only the retry button asks again", async () => {
      const calls = mockBackend({ role: "employee" }, () => ({ status: 500, body: { detail: "x" } }));

      // Промышленное умолчание `QueryClient` (3 повтора): запрос обязан его переопределить.
      const { queryClient } = renderApp("/my-leave", { retry: 3 });
      // Ошибка показывается после ПОСЛЕДНЕЙ попытки: при трёх автоповторах их бы уже посчитали.
      await screen.findByText("Не удалось загрузить данные");
      await settled(queryClient);

      expect(calls.balances).toBe(1);
    });

    it("a burst of clicks on the retry button sends one request (the button's behaviour, not a check of the cancelRefetch flag)", async () => {
      const retryGate = deferred<Reply>();
      let attempt = 0;
      const calls = mockBackend({ role: "employee" }, () => {
        attempt += 1;
        return attempt === 1 ? { status: 500, body: { detail: "x" } } : retryGate.promise;
      });

      const { queryClient } = renderApp("/my-leave");
      const button = await screen.findByRole("button", { name: "Повторить" });
      expect(calls.balances).toBe(1);

      fireEvent.click(button);
      fireEvent.click(button);
      fireEvent.click(button);
      // Все запросы от нажатий уже начались (синхронно) и висят на шлюзе: отпускаем его и
      // считаем после того, как больше ничего не в полёте.
      await act(async () => {
        retryGate.resolve({ status: 200, body: balancesResponse() });
      });
      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      await settled(queryClient);
      expect(calls.balances).toBe(2);
    });
  });
});

describe("the minus of other working years (FR-BAL-002/3, requirements §13 п. 83, ui.md §6)", () => {
  async function renderWith(overrides: Parameters<typeof leaveTypeBalanceResponse>[0]) {
    mockBackend({ role: "employee" }, () => ({
      status: 200,
      body: balancesResponse([leaveTypeBalanceResponse(overrides)]),
    }));
    renderApp("/my-leave");
    return screen.findByLabelText("Ежегодный оплачиваемый отпуск");
  }

  it("says how much of the minus the server has taken from the other years", async () => {
    const block = await renderWith({
      balance: "14.00",
      total_balance: "14.00",
      netted_between_years: "12.50",
    });

    expect(
      within(block).getByText("Минус одних рабочих лет вычтен из остатка других: 12,5 кал. дн."),
    ).toBeInTheDocument();
    expect(within(block).getAllByText("14 кал. дн.")).toHaveLength(2); // числа - как прислал сервер
  });

  it.each([["0.00"], [undefined]])("says nothing when the server sent %s", async (netted) => {
    const block = await renderWith({ netted_between_years: netted as string });

    expect(within(block).queryByText(/Минус одних рабочих лет/)).not.toBeInTheDocument();
  });
});

describe("reserved by requests (T-M3-05, requirements §13 п. 50, ui.md §6)", () => {
  const LABEL = "Зарезервировано заявками";

  async function renderWith(body: ReturnType<typeof balancesResponse>) {
    mockBackend({ role: "employee" }, () => ({ status: 200, body }));
    renderApp("/my-leave");
    return screen.findByLabelText("Ежегодный оплачиваемый отпуск");
  }

  it("shows the value the server sent in the block of the kind, as sent, without arithmetic", async () => {
    // Числа нарочно не сходятся с остатком: клиент не вычитает резерв из остатка.
    const block = await renderWith(
      balancesResponse([
        leaveTypeBalanceResponse({ balance: "30.00", total_balance: "30.00", reserved_by_requests: "28.00" }),
      ]),
    );

    const item = within(block).getByText(LABEL).closest(".ant-descriptions-item");
    expect(item).toHaveTextContent("28 кал. дн.");
    expect(within(block).getAllByText("30 кал. дн.").length).toBeGreaterThan(0);
  });

  it("shows zero as a value, not as a missing row", async () => {
    const block = await renderWith(
      balancesResponse([leaveTypeBalanceResponse({ reserved_by_requests: "0.00" })]),
    );

    expect(within(block).getByText(LABEL).closest(".ant-descriptions-item")).toHaveTextContent("0 кал. дн.");
    // Подходит под тот же шаблон, что считает сквозной сценарий (`e2e/ldap-login.spec.ts`).
    expect(within(block).getAllByText(/^\d+(,\d+)? кал\. дн\.$/)).toHaveLength(3);
  });

  it("has no row when the server did not send the field (an older server)", async () => {
    const one = leaveTypeBalanceResponse();
    delete (one as { reserved_by_requests?: string }).reserved_by_requests;
    const block = await renderWith(balancesResponse([one]));

    expect(within(block).queryByText(LABEL)).not.toBeInTheDocument();
  });

  it("does not mark the value as a forecast and does not depend on the date of the view", async () => {
    const block = await renderWith(
      balancesResponse(
        [leaveTypeBalanceResponse({ forecast_accrual: "9.99", reserved_by_requests: "5.00" })],
        { as_of: "2026-12-31", is_forecast: true },
      ),
    );

    expect(within(block).getByText(LABEL)).toBeInTheDocument();
    expect(within(block).queryByText(`${LABEL} (прогноз)`)).not.toBeInTheDocument();
  });

  it("shows the row in the block of every kind", async () => {
    mockBackend({ role: "employee" }, () => ({
      status: 200,
      body: balancesResponse([
        leaveTypeBalanceResponse({ reserved_by_requests: "3.00" }),
        leaveTypeBalanceResponse({
          leave_type_id: 2,
          code: "time_off",
          name: "Отгул",
          reserved_by_requests: "1.00",
        }),
      ]),
    }));
    renderApp("/my-leave");
    const main = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
    const other = screen.getByLabelText("Отгул");

    expect(within(main).getByText(LABEL).closest(".ant-descriptions-item")).toHaveTextContent("3 кал. дн.");
    expect(within(other).getByText(LABEL).closest(".ant-descriptions-item")).toHaveTextContent("1 кал. дн.");
  });
});

describe("self-service follows the employee card, not the role (requirements §7, §13 п. 22)", () => {
  it.each(["employee", "hr_admin", "accountant", "system_admin"])(
    "shows the «Мой отпуск» menu item to %s WITH a card",
    async (role) => {
      mockBackend({ role });

      renderApp("/my-leave");

      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      expect(screen.getByRole("menuitem", { name: "Мой отпуск" })).toBeInTheDocument();
    },
  );

  it.each(["employee", "hr_admin", "accountant", "system_admin"])(
    "has no «Мой отпуск» item for %s WITHOUT a card",
    async (role) => {
      const calls = mockBackend({ role, employee_id: null });

      renderApp("/");

      // Дожидаемся оболочки: у роли без карточки есть либо другой раздел, либо заглушка.
      await screen.findByRole("button", { name: "Выйти" });
      expect(screen.queryByRole("menuitem", { name: "Мой отпуск" })).not.toBeInTheDocument();
      expect(calls.balances).toBe(0);
    },
  );

  it("a direct URL without a card gives «no access», not a broken page, and asks nothing", async () => {
    const calls = mockBackend({ role: "hr_admin", employee_id: null });

    renderApp("/my-leave");

    expect(
      await screen.findByText("Доступ запрещён. Обратитесь к HR-администратору."),
    ).toBeInTheDocument();
    expect(calls.balances).toBe(0);
    expect(screen.getByRole("button", { name: "На доступную страницу" })).toBeInTheDocument();
  });
});

describe("start page (ui.md §2.3)", () => {
  it.each([
    ["employee", 7, "/my-leave"],
    ["hr_admin", 7, "/my-leave"],
    ["accountant", 7, "/my-leave"],
    ["system_admin", 7, "/admin/ldap-settings"],
    ["system_admin", null, "/admin/ldap-settings"],
    ["hr_admin", null, "/employees"],
  ])("%s with employee_id=%s starts on %s", async (role, employeeId, expectedPath) => {
    mockBackend({ role, employee_id: employeeId });

    const { router } = renderApp("/");

    await waitFor(() => expect(router.state.location.pathname).toBe(expectedPath));
  });

  it.each(["employee", "accountant"])(
    "keeps the stub only for %s WITHOUT a card (no section is available)",
    async (role) => {
      mockBackend({ role, employee_id: null });

      renderApp("/");

      expect(await screen.findByText("Разделы этой роли ещё не готовы")).toBeInTheDocument();
    },
  );
});


describe("balance on a date (T-M2-31, BR-8)", () => {
  /** Часовой пояс и «сейчас» задаются тестом: от них зависят и граница «сегодня», и формат
   * отправки. Фальшивыми делаются только часы `Date` - таймеры react-query и `waitFor` живые. */
  function at(tz: string, nowUtc: string) {
    vi.stubEnv("TZ", tz);
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(nowUtc));
  }

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs(); // возвращает TZ, каким был
  });

  async function pick(day: string) {
    // Ввод текстом в формате элемента (ДД.ММ.ГГГГ) и Enter - так же, как это делает человек.
    const input = await screen.findByLabelText("Остаток на дату");
    const [y, m, d] = day.split("-");
    fireEvent.change(input, { target: { value: `${d}.${m}.${y}` } });
    fireEvent.keyDown(input, { key: "Enter", keyCode: 13 });
  }

  it("asks WITHOUT a date by default, so the server answers for its own today", async () => {
    const calls = mockBackend({ role: "employee" });

    renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

    expect(calls.asOf).toEqual([null]);
  });

  it("sends the CHOSEN date as YYYY-MM-DD in a zone east of UTC, not a day earlier (Р-2)", async () => {
    at("Asia/Tokyo", "2026-10-26T03:00:00Z");
    // Предусловие теста: пояс действительно применён (иначе тест зелёный на любом коде).
    expect(new Date(2026, 9, 20).getTimezoneOffset()).toBe(-540);
    const calls = mockBackend({ role: "employee" });
    renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

    await pick("2026-10-20");

    await waitFor(() => expect(calls.asOf).toEqual([null, "2026-10-20"]));
  });

  it("sends the chosen date unchanged in a zone west of UTC as well", async () => {
    at("America/Los_Angeles", "2026-10-26T20:00:00Z");
    expect(new Date(2026, 9, 20).getTimezoneOffset()).toBe(420);
    const calls = mockBackend({ role: "employee" });
    renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

    await pick("2026-10-20");

    await waitFor(() => expect(calls.asOf).toEqual([null, "2026-10-20"]));
  });

  it("clearing the date goes back to a request without a date", async () => {
    const calls = mockBackend({ role: "employee" });
    renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
    await pick("2026-03-20");
    await waitFor(() => expect(calls.asOf).toEqual([null, "2026-03-20"]));

    const clear = document.querySelector(".ant-picker-clear") as HTMLElement;
    fireEvent.mouseDown(clear);
    fireEvent.click(clear);

    await waitFor(() => expect(calls.asOf[calls.asOf.length - 1]).toBeNull());
  });

  /** Ячейка панели выбора за день `YYYY-MM-DD` и признак «недоступна». */
  function cell(day: string): HTMLElement | null {
    return document.querySelector(`td[title="${day}"]`);
  }
  function openPanel() {
    const input = screen.getByLabelText("Остаток на дату");
    fireEvent.mouseDown(input);
    fireEvent.focus(input);
    fireEvent.click(input);
  }

  /** Ответ сервера для `asOf`: признак прогноза называет СЕРВЕР по своему бизнес-дню `serverDay`
   * (тест играет сервер; клиент в этом сравнении не участвует). */
  function serverAt(serverDay: string) {
    return (asOf: string | null) => {
      const forecast = asOf !== null && asOf > serverDay;
      return {
        status: 200,
        body: balancesResponse(
          [
            leaveTypeBalanceResponse(
              forecast ? { balance: "21.00", total_balance: "21.00", forecast_accrual: "2.33" } : {},
            ),
          ],
          { as_of: asOf ?? serverDay, today: serverDay, is_forecast: forecast },
        ),
      };
    };
  }
  const FORECAST_CAPTION = "Прогноз, в журнал не записано";

  // T-M2-33 (Ф-5): граница выбора даты по `today` из ответа (T-M2-34) ушла вместе с запретом
  // будущей даты. Свойство, которое доказывали её тесты, - «клиент не считает бизнес-день сам, ни
  // по часам браузера, ни по UTC» - теперь доказывается тем же приёмом на подписи прогноза: ТЕ ЖЕ
  // моменты и пояса браузера, одна и та же выбранная дата, признак сервера включён - подпись есть,
  // выключен - подписи нет. Ожидание сменилось с «ячейка недоступна» на «подпись по признаку»,
  // ослабления нет: сравнения дат на клиенте по-прежнему нет, и тест на это краснеет, если оно
  // появится (подпись пойдёт за часами браузера, а не за признаком).
  const CLOCKS = [
    // [название, пояс браузера, момент UTC, бизнес-день сервера, выбранная дата]
    ["east of UTC (Tokyo: browser says 27.10, server says 26.10, Р-1)", "Asia/Tokyo", "2026-10-26T16:00:00Z", "2026-10-26", "2026-10-27"],
    ["a moment where the UTC date and the MOSCOW date differ (T-M2-34)", "Europe/Moscow", "2026-11-12T22:00:00Z", "2026-11-13", "2026-11-14"],
    ["a browser clock six days behind the server (T-M2-34)", "UTC", "2026-10-20T12:00:00Z", "2026-10-26", "2026-10-24"],
    ["west of UTC (Los Angeles: UTC today is already tomorrow, Р-1)", "America/Los_Angeles", "2026-10-27T03:00:00Z", "2026-10-27", "2026-10-28"],
  ] as const;

  it.each(CLOCKS)(
    "the forecast caption follows the SERVER's flag, not the browser clock: %s",
    async (_name, zone, nowUtc, serverDay, chosen) => {
      at(zone, nowUtc);
      const flag = { forecast: false };
      mockBackend({ role: "employee" }, (asOf) => {
        const reply = serverAt(serverDay)(asOf);
        // Признак задаёт тест, а не сравнение дат: при ТЕХ ЖЕ датах он включается и выключается.
        const body = { ...reply.body, is_forecast: flag.forecast };
        return { status: 200, body };
      });
      renderApp("/my-leave");
      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

      await pick(chosen);
      await screen.findByText(`Остаток на ${chosen.split("-").reverse().join(".")}`);
      await waitFor(() => expect(screen.queryByText(FORECAST_CAPTION)).not.toBeInTheDocument());

      flag.forecast = true;
      await pick(serverDay); // другая дата, тот же ответ с признаком: подпись есть
      await screen.findByText(FORECAST_CAPTION);
    },
  );

  it("the picker has NO upper bound: far dates are ordinary cells, whatever the answer said (T-M2-33)", async () => {
    at("UTC", "2026-10-26T12:00:00Z");
    mockBackend({ role: "employee" }, serverAt("2026-10-26"));
    renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

    openPanel();

    await waitFor(() => expect(cell("2026-10-26")).not.toBeNull());
    expect(cell("2026-10-27")).not.toHaveClass("ant-picker-cell-disabled");
    expect(cell("2026-10-31")).not.toHaveClass("ant-picker-cell-disabled");
  });

  it("the control is ON before the first answer: no boundary needs the server's day (T-M2-33)", async () => {
    // Раньше (T-M2-34) здесь ожидалось «выключен»: граница выбора требовала бизнес-дня сервера.
    // Границы нет - дню сервера нечего решать, и ожидание сменилось на «включён».
    const gate = deferred<Reply>();
    mockBackend({ role: "employee" }, () => gate.promise);
    renderApp("/my-leave");

    const picker = await screen.findByLabelText("Остаток на дату");
    expect(picker).not.toBeDisabled();

    gate.resolve({ status: 200, body: balancesResponse() });
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
  });

  it("an answer WITHOUT the flag shows no forecast caption: a missing flag is not a forecast (PR #196 review, T-M2-33)", async () => {
    // Клиент тело ответа во время выполнения не проверяет (T-M2-25): сервер старой версии
    // признака не пришлёт. Раньше отсутствие `today` держало элемент выключенным, теперь
    // отсутствие `is_forecast` не включает подпись - тот же принцип «нет данных - не выдумывать».
    const { is_forecast: _omitted, ...withoutFlag } = balancesResponse();
    mockBackend({ role: "employee" }, () => ({
      status: 200,
      body: withoutFlag as unknown as ReturnType<typeof balancesResponse>,
    }));
    renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

    expect(screen.queryByText(FORECAST_CAPTION)).not.toBeInTheDocument();
    expect(screen.getByText("Остаток на 26.10.2026")).toBeInTheDocument();
  });

  it("when the first load fails the control stays available, and a retry answers (T-M2-33)", async () => {
    let attempt = 0;
    mockBackend({ role: "employee" }, () =>
      ++attempt === 1 ? { status: 500, body: {} } : { status: 200, body: balancesResponse() },
    );
    renderApp("/my-leave");

    await screen.findByRole("button", { name: /повторить/i });
    expect(screen.getByLabelText("Остаток на дату")).not.toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: /повторить/i }));
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
  });

  describe("forecast on a future date (T-M2-33, FR-BAL-002/2, ui.md §6)", () => {
    it("says in words: not in the journal, only accrual, the days of requests shown apart and not subtracted, planned leave not counted, the journal date", async () => {
      mockBackend({ role: "employee" }, serverAt("2026-10-26"));
      renderApp("/my-leave");
      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      expect(screen.queryByText(FORECAST_CAPTION)).not.toBeInTheDocument();

      await pick("2026-12-31");

      await screen.findByText(FORECAST_CAPTION);
      expect(screen.getByText(/только начисление по действующим правилам/)).toBeInTheDocument();
      expect(screen.getByText(/дни заявок на согласовании показаны отдельно/)).toBeInTheDocument();
      expect(screen.getByText(/из остатка не вычтены; запланированные отпуска графика не учтены/)).toBeInTheDocument();
      expect(screen.getByText(/записаны по 26\.10\.2026 включительно/)).toBeInTheDocument();
      expect(screen.getByText("Прогноз остатка на 31.12.2026")).toBeInTheDocument();
    });

    it("marks the numbers as a forecast and shows the server's accrual line as sent, without arithmetic", async () => {
      mockBackend({ role: "employee" }, () => ({
        status: 200,
        body: balancesResponse(
          // Числа нарочно НЕ сходятся (21,00 - 18,67 не равно 9,99): клиент не вычисляет разность,
          // он показывает то, что сказал сервер.
          [leaveTypeBalanceResponse({ balance: "21.00", total_balance: "30.00", forecast_accrual: "9.99" })],
          { as_of: "2026-12-31", is_forecast: true },
        ),
      }));
      renderApp("/my-leave");
      const block = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

      expect(within(block).getByText("Остаток за текущий рабочий год (прогноз)")).toBeInTheDocument();
      expect(within(block).getByText("Всего по всем рабочим годам (прогноз)")).toBeInTheDocument();
      const accrual = within(block).getByText("Начислится к дате (в журнал не записано)");
      expect(accrual.closest(".ant-descriptions-item")).toHaveTextContent("+9,99 кал. дн.");
      expect(within(block).getByText("21 кал. дн.")).toBeInTheDocument();
      expect(within(block).getByText("30 кал. дн.")).toBeInTheDocument();
    });

    it("marks only the kind the forecast was computed for: a kind without accrual keeps plain labels (PR #201 check, П-1)", async () => {
      mockBackend({ role: "employee" }, () => ({
        status: 200,
        body: balancesResponse(
          [
            leaveTypeBalanceResponse({ balance: "21.00", total_balance: "30.00", forecast_accrual: "9.99" }),
            leaveTypeBalanceResponse({
              leave_type_id: 2,
              code: "time_off",
              name: "Отгул",
              balance: "0",
              total_balance: "5.00",
              forecast_accrual: null,
            }),
          ],
          { as_of: "2026-12-31", is_forecast: true },
        ),
      }));
      renderApp("/my-leave");
      const main = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
      const other = screen.getByLabelText("Отгул");

      // Подпись в шапке - свойство ответа; блоки - свойство вида.
      expect(screen.getByText(FORECAST_CAPTION)).toBeInTheDocument();
      expect(within(main).getByText("Остаток за текущий рабочий год (прогноз)")).toBeInTheDocument();
      expect(within(main).getByText(/Начислится к дате/)).toBeInTheDocument();
      expect(within(main).getByText("История (записано по 26.10.2026)")).toBeInTheDocument();
      expect(within(other).getByText("Остаток за текущий рабочий год")).toBeInTheDocument();
      expect(within(other).getByText("Всего по всем рабочим годам")).toBeInTheDocument();
      expect(within(other).queryByText(/прогноз/)).not.toBeInTheDocument();
      expect(within(other).queryByText(/Начислится к дате/)).not.toBeInTheDocument();
      expect(within(other).getByText("История")).toBeInTheDocument();
    });

    it("keeps the history RECORDED and names the journal date in its heading (Ф-2)", async () => {
      mockBackend({ role: "employee" }, () => ({
        status: 200,
        body: balancesResponse(
          [
            leaveTypeBalanceResponse({
              balance: "21.00",
              total_balance: "21.00",
              forecast_accrual: "2.33",
              history: [],
              accrual_years: [accrualYearResponse({ accrued: "18.67" })],
            }),
          ],
          { as_of: "2026-12-31", today: "2026-10-26", is_forecast: true },
        ),
      }));
      renderApp("/my-leave");
      const block = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

      expect(within(block).getByText("История (записано по 26.10.2026)")).toBeInTheDocument();
      // Свёрнутое начисление года - записанная сумма сервера, рядом с прогнозом, а не вместо него.
      expect(within(block).getByText(/18,67/)).toBeInTheDocument();
    });

    it("without the flag the screen is the usual one: no caption, no accrual line, plain labels", async () => {
      mockBackend({ role: "employee" });
      renderApp("/my-leave");
      const block = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

      expect(screen.queryByText(FORECAST_CAPTION)).not.toBeInTheDocument();
      expect(within(block).queryByText(/Начислится к дате/)).not.toBeInTheDocument();
      expect(within(block).getByText("Остаток за текущий рабочий год")).toBeInTheDocument();
      expect(within(block).getByText("История")).toBeInTheDocument();
    });

    it("shows the server's refusal beyond the horizon as text, without the machine prefix", async () => {
      mockBackend({ role: "employee" }, (asOf) =>
        asOf === null
          ? { status: 200, body: balancesResponse() }
          : {
              status: 400,
              body: { detail: "as_of: Прогноз считается не дальше чем на 5 лет вперёд." },
            },
      );
      renderApp("/my-leave");
      await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

      await pick("2040-01-01");

      await screen.findByText("Дата недоступна");
      expect(screen.getByText("Прогноз считается не дальше чем на 5 лет вперёд.")).toBeInTheDocument();
      expect(screen.queryByText(/as_of:/)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /повторить/i })).not.toBeInTheDocument();
    });
  });

  it("a date before the hire date: the screen says the employee was not hired yet (Р-3)", async () => {
    const calls = mockBackend({ role: "employee" }, (asOf) =>
      asOf === null
        ? { status: 200, body: balancesResponse() }
        : {
            status: 200,
            body: balancesResponse(
              [
                leaveTypeBalanceResponse({
                  working_year_start: null,
                  working_year_end: null,
                  balance: "0",
                  total_balance: "0",
                  history: [],
                }),
              ],
              { as_of: asOf },
            ),
          },
    );
    renderApp("/my-leave");
    const block = await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
    expect(within(block).queryByText(/ещё не принят/)).not.toBeInTheDocument();

    await pick("2026-01-05");

    await waitFor(() => expect(calls.asOf).toEqual([null, "2026-01-05"]));
    expect(await screen.findByText(/ещё не принят: рабочего года нет, остаток нулевой/)).toBeInTheDocument();
    expect(within(screen.getByLabelText("Ежегодный оплачиваемый отпуск")).getByText("Рабочий год")).toBeInTheDocument();
  });

  it("before the hire date with TWO leave types the note is said ONCE, in the header, not in every block (Р-3)", async () => {
    // Рабочего года нет у всех видов сразу: это свойство даты, а не вида.
    const noYear = (overrides: Parameters<typeof leaveTypeBalanceResponse>[0]) =>
      leaveTypeBalanceResponse({
        working_year_start: null,
        working_year_end: null,
        balance: "0",
        total_balance: "0",
        history: [],
        ...overrides,
      });
    mockBackend({ role: "employee" }, (asOf) =>
      asOf === null
        ? { status: 200, body: balancesResponse() }
        : {
            status: 200,
            body: balancesResponse(
              [
                noYear({ leave_type_id: 1, name: "Ежегодный оплачиваемый отпуск" }),
                noYear({ leave_type_id: 2, name: "Дополнительный отпуск" }),
              ],
              { as_of: asOf },
            ),
          },
    );
    renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

    await pick("2026-01-05");

    await screen.findByLabelText("Дополнительный отпуск");
    expect(screen.getAllByText(/ещё не принят/)).toHaveLength(1);
    for (const name of ["Ежегодный оплачиваемый отпуск", "Дополнительный отпуск"]) {
      expect(within(screen.getByLabelText(name)).queryByText(/ещё не принят/)).not.toBeInTheDocument();
    }
  });

  it("the hire date itself is an ordinary date: a working year, no note (Р-3)", async () => {
    mockBackend({ role: "employee" }, (asOf) => ({
      status: 200,
      body: balancesResponse(
        [leaveTypeBalanceResponse({ working_year_start: "2026-03-10", balance: "0", total_balance: "0" })],
        { as_of: asOf ?? "2026-10-26" },
      ),
    }));
    renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

    await pick("2026-03-10");

    expect(await screen.findByText("Остаток на 10.03.2026")).toBeInTheDocument();
    expect(screen.queryByText(/ещё не принят/)).not.toBeInTheDocument();
    expect(screen.getByText("10.03.2026 — 09.03.2027")).toBeInTheDocument();
  });

  it("a change of the date shows the skeleton in place of the blocks, keeps the control and does not keep the old numbers (Р-4)", async () => {
    const second = deferred<Reply>();
    mockBackend({ role: "employee" }, (asOf) =>
      asOf === null
        ? {
            status: 200,
            body: balancesResponse([leaveTypeBalanceResponse({ balance: "18.67", total_balance: "18.67" })]),
          }
        : second.promise,
    );
    const { container } = renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
    const controlBefore = screen.getByLabelText("Остаток на дату");

    await pick("2026-04-02");

    await waitFor(() => expect(container.querySelector("[data-skeleton-block]")).not.toBeNull());
    expect(screen.queryByLabelText("Ежегодный оплачиваемый отпуск")).not.toBeInTheDocument();
    expect(screen.queryByText("18,67 кал. дн.")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Остаток на дату")).toBe(controlBefore); // не размонтирован

    await act(async () => {
      second.resolve({
        status: 200,
        body: balancesResponse([leaveTypeBalanceResponse({ balance: "2.33", total_balance: "2.33" })], {
          as_of: "2026-04-02",
        }),
      });
    });
    expect((await screen.findAllByText("2,33 кал. дн.")).length).toBe(2);
    expect(container.querySelector("[data-skeleton-block]")).toBeNull();
    expect(screen.getByText("Остаток на 02.04.2026")).toBeInTheDocument(); // дата - та, что применил сервер
  });

  it("shows the date the SERVER applied, not the one that was typed (Р-1)", async () => {
    mockBackend({ role: "employee" }, (asOf) => ({
      status: 200,
      body: balancesResponse([leaveTypeBalanceResponse()], { as_of: asOf === null ? "2026-10-26" : "2026-04-01" }),
    }));
    renderApp("/my-leave");
    expect(await screen.findByText("Остаток на 26.10.2026")).toBeInTheDocument();

    await pick("2026-04-02");

    expect(await screen.findByText("Остаток на 01.04.2026")).toBeInTheDocument();
  });

  it("one request per change of the date, and none by itself afterwards (the GET writes to the journal)", async () => {
    const calls = mockBackend({ role: "employee" });
    renderApp("/my-leave");
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");
    await pick("2026-04-02");
    await waitFor(() => expect(calls.balances).toBe(2));
    await screen.findByLabelText("Ежегодный оплачиваемый отпуск");

    focusManager.setFocused(true);
    onlineManager.setOnline(true);
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });

    expect(calls.balances).toBe(2);
  });
});
