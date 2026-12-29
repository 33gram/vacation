import { Alert } from "antd";
import type { CSSProperties } from "react";

import { formatDate } from "../app/format";
import { formatQuantity, type BalanceChange } from "../entities/balance";

/** Полоса после смены даты приёма (`FR-BAL-003/6`, `ui.md` §6): остаток до и после - и тогда, когда
 * число не изменилось. Числа и день считает сервер. */
export function HireDateChangeAlert({
  change,
  onClose,
  style,
}: {
  change: BalanceChange | null;
  onClose: () => void;
  style?: CSSProperties;
}) {
  if (change === null) {
    return null;
  }
  const needsCheck = change.has_initial_balance || change.has_adjustments;
  return (
    <Alert
      type={needsCheck ? "warning" : "info"}
      showIcon
      closable
      style={style}
      message={`Остаток на ${formatDate(change.as_of)}: был ${formatQuantity(change.before)}, стал ${formatQuantity(change.after)}`}
      description={needsCheck ? "Проверьте начальный остаток и корректировки" : undefined}
      onClose={onClose}
    />
  );
}
