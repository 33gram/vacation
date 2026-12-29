import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, DatePicker, Descriptions, Row, Col, Modal, Space, Typography } from "antd";
import dayjs, { type Dayjs } from "dayjs";
import { useMemo, useState } from "react";
import { useParams } from "react-router-dom";

import { apiClient } from "../api/client";
import { detailText } from "../api/errors";
import { formatDate } from "../app/format";
import { ErrorLoadingState, LoadingState } from "../app/states";
import { useBusinessDay } from "../app/useBusinessDay";
import { AbsencesAfterTerminationAlert } from "../components/AbsencesAfterTerminationAlert";
import { EmployeeForm } from "../components/EmployeeForm";
import type { EmployeeFormValues } from "../components/EmployeeForm";
import { parseEmployeeFormError } from "../components/employeeFormError";
import type { EmployeeFormSubmitError } from "../components/employeeFormError";
import { HireDateChangeAlert } from "../components/HireDateChangeAlert";
import { TerminatedBalanceBlock } from "../components/TerminatedBalanceBlock";
import { lateEventsWarning, type AbsenceAfterTermination, type BalanceChange } from "../entities/balance";
import { departmentNameById } from "../entities/department";
import {
  AUTH_TYPE_LABELS,
  EMPLOYEE_CARD_BLOCKS,
  EMPLOYMENT_STATUS_LABELS,
  WORK_SCHEDULE_LABELS,
  employeeNameById,
  resolveName,
} from "../entities/employee";
import { useDepartmentsQuery } from "../entities/useDepartmentsQuery";
import { useAllEmployeesQuery } from "../entities/useEmployeesQuery";

function useEmployeeQuery(employeeId: number) {
  return useQuery({
    queryKey: ["employee", employeeId],
    queryFn: async () => {
      const { data, response } = await apiClient.GET("/api/employees/{employee_id}", {
        params: { path: { employee_id: employeeId } },
      });
      if (!data) {
        throw new Error(`GET /api/employees/${employeeId} failed with status ${response.status}`);
      }
      return data;
    },
  });
}

/** «Карточка записи» (`ui.md` §3, `T-M1-19`) — просмотр и правка в одном
 * месте: режим правки не отдельный маршрут, а переключение содержимого
 * ЭТОЙ страницы (`isEditing`). Руководитель разрешается по ПОЛНОМУ списку
 * сотрудников (`include_terminated: true`), а не по тому же списку, что
 * показывает `EmployeesPage` по умолчанию: руководитель может сам быть
 * уволен, но его ФИО в карточке подчинённого всё равно должно разрешиться
 * по имени, а не остаться голым id (то же самое верно и для выбора
 * руководителя в форме правки — уволенных отсеивает сервис, а не список). */
export function EmployeeCardPage() {
  const { id } = useParams<{ id: string }>();
  const employeeId = Number(id);
  const queryClient = useQueryClient();
  const [isEditing, setIsEditing] = useState(false);
  const [isDeactivateModalOpen, setIsDeactivateModalOpen] = useState(false);
  // Дата увольнения: значение по умолчанию - БИЗНЕС-ДЕНЬ из сессии (`T-M2-38`, `NFR-LOC-002`), а
  // не часы браузера. День берётся СНИМКОМ на момент ОТКРЫТИЯ окна (`openedDay`) и дальше сам не
  // меняется: `me` перезапрашивается при возврате фокуса, и без снимка дата сменилась бы под
  // рукой (измерено ревью PR #197: 31.12.2026 -> 01.01.2027). Выбор пользователя (`pickedDate`,
  // `null` - не выбирал) перекрывает умолчание; при каждом открытии он сбрасывается, снимок новый.
  // День неизвестен (`today` не пришёл или не дата) - поле пусто, подтверждение выключено.
  // ГРАНИЦА ОБЪЁМА: меняется только значение по умолчанию; допустимость будущей даты увольнения
  // здесь НЕ решается и ограничений в элемент не добавлено.
  const businessDay = useBusinessDay();
  const [openedDay, setOpenedDay] = useState<string | null>(null);
  const [pickedDate, setPickedDate] = useState<Dayjs | null>(null);
  const terminationDate = pickedDate ?? (openedDay === null ? null : dayjs(openedDay, "YYYY-MM-DD"));
  const openDeactivateModal = () => {
    setOpenedDay(businessDay);
    setPickedDate(null);
    setIsDeactivateModalOpen(true);
  };
  const [deactivateError, setDeactivateError] = useState<string | null>(null);
  // Предупреждение `FR-EMP-004/11` из ответа деактивации: окно закрывается, а это остаётся над
  // карточкой, пока его не закроют (деактивация прошла, отказа нет).
  const [deactivateWarning, setDeactivateWarning] = useState<string | null>(null);
  const [leftAbsences, setLeftAbsences] = useState<readonly AbsenceAfterTermination[]>();
  // Остаток до и после последней смены даты приёма (`FR-BAL-003/6`): снимок ответа правки.
  const [balanceChange, setBalanceChange] = useState<BalanceChange | null>(null);
  const [deactivating, setDeactivating] = useState(false);

  const employeeQuery = useEmployeeQuery(employeeId);
  const employeesQuery = useAllEmployeesQuery();
  const departmentsQuery = useDepartmentsQuery();

  const managerNames = useMemo(
    () => employeeNameById(employeesQuery.data ?? []),
    [employeesQuery.data],
  );
  const departmentNames = useMemo(
    () => departmentNameById(departmentsQuery.data ?? []),
    [departmentsQuery.data],
  );

  if (employeeQuery.isLoading || employeesQuery.isLoading || departmentsQuery.isLoading) {
    return <LoadingState shape={{ kind: "card", blocks: EMPLOYEE_CARD_BLOCKS }} />;
  }
  if (employeeQuery.isError) {
    return <ErrorLoadingState onRetry={() => employeeQuery.refetch()} />;
  }
  if (employeesQuery.isError) {
    return <ErrorLoadingState onRetry={() => employeesQuery.refetch()} />;
  }
  if (departmentsQuery.isError) {
    return <ErrorLoadingState onRetry={() => departmentsQuery.refetch()} />;
  }

  const employee = employeeQuery.data;
  if (!employee) {
    return null;
  }

  const statusLabel = EMPLOYMENT_STATUS_LABELS[employee.employment_status] ?? employee.employment_status;
  const statusText =
    employee.employment_status === "terminated" && employee.termination_date
      ? `${statusLabel} с ${formatDate(employee.termination_date)}`
      : statusLabel;

  // Прежний остаток после правки и увольнения неверен. Кэш УДАЛЯЕТСЯ, а не помечается устаревшим:
  // устаревшее число стояло бы на экране до нового ответа, рядом с новой полосой (`ui.md` §6).
  const forgetBalances = () => queryClient.removeQueries({ queryKey: ["balances", employeeId] });

  const handleSubmit = async (values: EmployeeFormValues): Promise<EmployeeFormSubmitError | null> => {
    // PUT — полная замена (`EmployeeUpdate`): отправляется ВЕСЬ состав
    // полей формы, а не только изменённое — `EmployeeForm.handleFinish`
    // строит `values` из формы целиком, здесь ничего не подмешивается и
    // ничего не убирается.
    const { data, error } = await apiClient.PUT("/api/employees/{employee_id}", {
      params: { path: { employee_id: employeeId } },
      body: {
        full_name: values.full_name,
        personnel_number: values.personnel_number,
        department_id: values.department_id,
        position: values.position,
        hire_date: values.hire_date,
        initial_balance: values.initial_balance,
        manager_id: values.manager_id,
        email: values.email,
        work_schedule_type: values.work_schedule_type,
        leave_category: values.leave_category,
        auth_type: values.auth_type,
        new_password: values.password,
      },
    });

    if (error) {
      return parseEmployeeFormError(error.detail, "Не удалось сохранить карточку.");
    }

    const { balance_change: change, ...card } = data;
    forgetBalances();
    await queryClient.setQueryData(["employee", employeeId], card);
    await queryClient.invalidateQueries({ queryKey: ["employees"] });
    setBalanceChange(change ?? null); // сервер старой версии поля не пришлёт
    setIsEditing(false);
    return null;
  };

  // Отдельное действие карточки, НЕ поле формы правки (`FR-EMP-004`):
  // `EmployeeUpdate`/`handleSubmit` выше про деактивацию ничего не знает,
  // и наоборот — этот запрос никогда не идёт вместе с PUT.
  const handleDeactivate = async () => {
    if (terminationDate === null) {
      return;
    }
    setDeactivateError(null);
    setDeactivating(true);
    const { data, error } = await apiClient.POST("/api/employees/{employee_id}/deactivate", {
      params: { path: { employee_id: employeeId } },
      body: { termination_date: terminationDate.format("YYYY-MM-DD") },
    });
    setDeactivating(false);

    if (error) {
      setDeactivateError(detailText(error.detail) ?? "Не удалось деактивировать сотрудника.");
      return;
    }

    // В кэш карточки уходит сама карточка, без полей предупреждений.
    const {
      events_after_termination: lateEvents,
      absences_after_termination: absences,
      ...card
    } = data;
    forgetBalances();
    await queryClient.setQueryData(["employee", employeeId], card);
    await queryClient.invalidateQueries({ queryKey: ["employees"] });
    setDeactivateWarning(lateEventsWarning(lateEvents));
    setLeftAbsences(absences);
    setIsDeactivateModalOpen(false);
  };

  return (
    <div>
      <Space align="center" style={{ width: "100%", justifyContent: "space-between" }}>
        <div>
          <Typography.Title level={3} style={{ margin: 0 }}>
            {employee.full_name}
          </Typography.Title>
          <Typography.Text type={employee.employment_status === "terminated" ? "danger" : "success"}>
            {statusText}
          </Typography.Text>
        </div>
        {!isEditing && (
          <Space>
            {employee.employment_status === "active" && employee.can_deactivate && (
              <Button danger onClick={openDeactivateModal}>
                Деактивировать
              </Button>
            )}
            <Button onClick={() => setIsEditing(true)}>Редактировать</Button>
          </Space>
        )}
      </Space>

      <Modal
        title="Деактивировать сотрудника"
        open={isDeactivateModalOpen}
        onOk={handleDeactivate}
        onCancel={() => setIsDeactivateModalOpen(false)}
        confirmLoading={deactivating}
        okText="Деактивировать"
        okButtonProps={{ danger: true, disabled: terminationDate === null }}
        cancelText="Отмена"
      >
        <Typography.Paragraph>
          {employee.full_name} будет скрыт(а) из активных списков; история отсутствий сохранится.
        </Typography.Paragraph>
        <Typography.Text>Дата увольнения</Typography.Text>
        <DatePicker
          aria-label="Дата увольнения"
          format="DD.MM.YYYY"
          value={terminationDate}
          onChange={(value) => value && setPickedDate(value)}
          style={{ width: "100%", marginTop: 8 }}
        />
        {deactivateError && (
          <Alert type="error" message={deactivateError} showIcon style={{ marginTop: 16 }} />
        )}
      </Modal>

      <HireDateChangeAlert
        change={balanceChange}
        onClose={() => setBalanceChange(null)}
        style={{ marginTop: 16 }}
      />
      {deactivateWarning && (
        <Alert
          type="warning"
          showIcon
          closable
          style={{ marginTop: 16 }}
          message={deactivateWarning}
          description="Сотрудник деактивирован. Исправление - ручная корректировка остатка с датой не позже даты увольнения."
          onClose={() => setDeactivateWarning(null)}
        />
      )}
      <AbsencesAfterTerminationAlert
        absences={leftAbsences}
        onClose={() => setLeftAbsences(undefined)}
        style={{ marginTop: 16 }}
      />

      {isEditing ? (
        <div style={{ marginTop: 24, maxWidth: 480 }}>
          <EmployeeForm
            mode="edit"
            initialValues={employee}
            departments={departmentsQuery.data ?? []}
            managerOptions={employeesQuery.data ?? []}
            onSubmit={handleSubmit}
          />
          <Button onClick={() => setIsEditing(false)}>Отмена</Button>
        </div>
      ) : (
        <Row gutter={32} style={{ marginTop: 24 }}>
          <Col span={12}>
            <Descriptions column={1} title="Организационные данные" bordered size="small">
              <Descriptions.Item label="Табельный номер">
                <span style={{ fontVariantNumeric: "tabular-nums" }}>{employee.personnel_number}</span>
              </Descriptions.Item>
              <Descriptions.Item label="Подразделение">
                {resolveName(employee.department_id, departmentNames)}
              </Descriptions.Item>
              <Descriptions.Item label="Должность">{employee.position}</Descriptions.Item>
              <Descriptions.Item label="Дата приёма">{formatDate(employee.hire_date)}</Descriptions.Item>
              <Descriptions.Item label="Руководитель">
                {resolveName(employee.manager_id, managerNames)}
              </Descriptions.Item>
            </Descriptions>
          </Col>
          <Col span={12}>
            <Descriptions column={1} title="Условия работы" bordered size="small">
              <Descriptions.Item label="E-mail">{employee.email}</Descriptions.Item>
              <Descriptions.Item label="График работы">
                {WORK_SCHEDULE_LABELS[employee.work_schedule_type] ?? employee.work_schedule_type}
              </Descriptions.Item>
              <Descriptions.Item label="Категория для расчёта">
                {employee.leave_category ?? "—"}
              </Descriptions.Item>
              <Descriptions.Item label="Способ входа">
                {AUTH_TYPE_LABELS[employee.auth_type] ?? employee.auth_type}
              </Descriptions.Item>
            </Descriptions>
          </Col>
        </Row>
      )}

      {!isEditing && employee.employment_status === "terminated" && employee.termination_date && (
        <TerminatedBalanceBlock employeeId={employee.id} terminationDate={employee.termination_date} />
      )}
    </div>
  );
}
