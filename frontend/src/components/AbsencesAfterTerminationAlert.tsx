import { Alert } from "antd";
import type { CSSProperties } from "react";

import { formatDate } from "../app/format";
import { formatAmount, type AbsenceAfterTermination } from "../entities/balance";

/** Согласованные отсутствия, которые заканчиваются позже даты увольнения (`FR-EMP-004/13`,
 * `T-M3-34`, `ui.md` §6). Список присылает сервер; пустой (или сервер старой версии его не прислал)
 * - ничего не рисуется. Нужна ли корректировка использованной части, тоже говорит сервер
 * (`adjust_used_part`). С `onClose` - закрываемая полоса над карточкой, без него - блок остатка. */
export function AbsencesAfterTerminationAlert({
  absences,
  onClose,
  style,
}: {
  absences: readonly AbsenceAfterTermination[] | undefined;
  onClose?: () => void;
  style?: CSSProperties;
}) {
  if (!absences || absences.length === 0) {
    return null;
  }
  return (
    <Alert
      type="warning"
      showIcon
      closable={onClose !== undefined}
      onClose={onClose}
      style={style}
      message="Согласованные отсутствия заканчиваются позже даты увольнения: отмените их"
      description={
        <ul style={{ margin: 0, paddingInlineStart: 20 }}>
          {absences.map((absence) => (
            <li key={absence.request_id}>
              {`${absence.leave_type_name}, ${formatDate(absence.start_date)} — ${formatDate(absence.end_date)}, ${formatAmount(absence.quantity, absence.unit)}: ${
                absence.charged
                  ? "списано с остатка на дату увольнения"
                  : "с остатка на дату увольнения не списано"
              }${
                absence.adjust_used_part
                  ? "; отмена вернёт и дни, использованные до увольнения: внесите их корректировкой остатка"
                  : ""
              }`}
            </li>
          ))}
        </ul>
      }
    />
  );
}
