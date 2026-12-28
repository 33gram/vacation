import { Alert, Space, Table, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";

import { prefixedMessages } from "../api/errors";
import { formatDate } from "../app/format";
import { EmptyState, ErrorLoadingState, LoadingState } from "../app/states";
import {
  formatAmount,
  formatQuantity,
  lateEventsWarning,
  nettedYearsNote,
  type LeaveTypeBalance,
} from "../entities/balance";
import { BalancesLoadError, useMyBalancesQuery } from "../entities/useMyBalancesQuery";
import { AbsencesAfterTerminationAlert } from "./AbsencesAfterTerminationAlert";

function isNegative(value: string): boolean {
  // Строковая проверка знака, без арифметики над остатком (`FR-BAL-002`: считает сервер).
  return value.startsWith("-") && formatQuantity(value) !== "0";
}

function closeoutMark(balances: readonly LeaveTypeBalance[]) {
  for (const balance of balances) {
    const entry = balance.history.find((item) => item.entry_type === "termination_closeout");
    if (entry) {
      return { author: entry.actor_name };
    }
  }
  return null;
}

function columns(yearRange: string): ColumnsType<LeaveTypeBalance> {
  const amount = (value: string, row: LeaveTypeBalance) =>
    // `forecast_accrual` не `null` - числа вида расчётные (`T-M2-33`), это названо у числа.
    `${formatAmount(value, row.unit)}${(row.forecast_accrual ?? null) !== null ? " (прогноз)" : ""}`;
  return [
    { title: "Вид отпуска", dataIndex: "name" },
    { title: "Всего по всем рабочим годам", dataIndex: "total_balance", align: "right", render: amount },
    { title: `За рабочий год ${yearRange}`, dataIndex: "balance", align: "right", render: amount },
  ];
}

/** Остаток уволенного в его карточке (`FR-EMP-004/10`, `T-M1-37`, `ui.md` §6): только чтение,
 * связанный блок «Карточки записи». Дата запроса - дата увольнения; что дата позже неё не
 * читается, держит и сервер (`FR-EMP-004/8`). Прогноз это или записанное, и есть ли отметка
 * фиксации, РЕШАЕТ СЕРВЕР (`is_forecast`, `has_termination_closeout`): клиент дат не сравнивает.
 * Число здесь - ОСТАТОК НА ДАТУ УВОЛЬНЕНИЯ, он выводится при чтении журнала и НЕ неизменен
 * (меняется при исправлении даты приёма и при корректировке с датой не позже увольнения), поэтому
 * подпись называет не число «зафиксированным», а ОТМЕТКУ о фиксации: дату и автора (ревью PR #207,
 * находка 1). Автор - из истории основного вида в ответе (событие `termination_closeout`); нет в
 * ответе - отметка без автора. Этот `GET` пишет в журнал ленивое начисление (до даты увольнения),
 * как и в «Мой отпуск». */
export function TerminatedBalanceBlock({
  employeeId,
  terminationDate,
}: {
  employeeId: number;
  terminationDate: string;
}) {
  const query = useMyBalancesQuery(employeeId, terminationDate);
  const date = formatDate(terminationDate);

  return (
    <section aria-label="Остаток отпуска на дату увольнения" style={{ marginTop: 32 }}>
      <Typography.Title level={4}>{`Остаток отпуска на дату увольнения ${date}`}</Typography.Title>
      {renderBody()}
    </section>
  );

  function renderBody() {
    if (query.isLoading) {
      // ОЦЕНКА: число видов отпуска приходит с ответом.
      return <LoadingState shape={{ kind: "table", rows: 2, columns: columns("").length }} />;
    }
    if (query.isError) {
      const failure = query.error;
      if (failure instanceof BalancesLoadError && failure.status === 400) {
        // Дата увольнения дальше предела прогноза (`FR-BAL-002/2`): текст сервера.
        const message =
          prefixedMessages(failure.detail, ["as_of"])?.[0]?.message ?? failure.detail ?? "";
        return <Alert type="warning" showIcon message="Остаток недоступен" description={message} />;
      }
      return <ErrorLoadingState onRetry={() => query.refetch({ cancelRefetch: false })} />;
    }
    const data = query.data;
    const balances = data?.balances ?? [];
    if (!data || balances.length === 0) {
      return (
        <>
          <AbsencesAfterTerminationAlert absences={data?.absences_after_termination} />
          <EmptyState
            title="Остатков нет"
            description="По карточке нет видов отпуска, по которым ведётся остаток."
          />
        </>
      );
    }
    const [first] = balances;
    const yearRange =
      first?.working_year_start && first.working_year_end
        ? `${formatDate(first.working_year_start)} — ${formatDate(first.working_year_end)}`
        : "—";
    return (
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {data.is_forecast === true ? (
          <Alert
            type="warning"
            showIcon
            message="Дата увольнения ещё не наступила: остаток расчётный"
            description="К записанному остатку, из которого согласованные отпуска уже вычтены, прибавлено только начисление по действующим правилам; расчётные числа в журнал не записаны."
          />
        ) : data.has_termination_closeout === true ? (
          <Alert
            type="info"
            showIcon
            message={`Отметка о фиксации: дата увольнения ${date}${
              closeoutMark(balances)?.author ? `, автор ${closeoutMark(balances)?.author}` : ""
            }`}
            description="Число ниже вычисляется при чтении журнала и может измениться при исправлениях (дата приёма, корректировка с датой не позже увольнения)."
          />
        ) : (
          <Alert type="info" showIcon message="Отметки о фиксации в журнале нет" />
        )}
        {lateEventsWarning(data.events_after_termination) !== null && (
          // `FR-EMP-004/11`: число присылает сервер (та же функция, что в ответе деактивации).
          <Alert
            type="warning"
            showIcon
            message={lateEventsWarning(data.events_after_termination)}
            description="Исправление - ручная корректировка остатка с датой не позже даты увольнения."
          />
        )}
        <AbsencesAfterTerminationAlert absences={data.absences_after_termination} />
        {balances.some((balance) => isNegative(balance.total_balance)) && (
          <Alert
            type="warning"
            showIcon
            message="Отрицательный остаток — отпуск, использованный авансом"
            description="Фиксация его не списывает; удержание при расчёте выполняется вне Системы (ст. 137 ТК РФ)."
          />
        )}
        <Table<LeaveTypeBalance>
          size="small"
          rowKey="leave_type_id"
          pagination={false}
          dataSource={balances}
          columns={columns(yearRange)}
        />
        {balances.map((balance) => {
          const note = nettedYearsNote(balance);
          return note === null ? null : (
            <Typography.Text key={balance.leave_type_id} type="secondary">
              {`${balance.name}. ${note}`}
            </Typography.Text>
          );
        })}
      </Space>
    );
  }
}
