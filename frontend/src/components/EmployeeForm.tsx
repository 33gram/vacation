import { Alert, Button, DatePicker, Form, Input, Radio, Select, Space } from "antd";
import dayjs, { type Dayjs } from "dayjs";
import { useState } from "react";

import { formatDate } from "../app/format";
import { formatQuantity } from "../entities/balance";
import { AUTH_TYPE_LABELS } from "../entities/employee";
import type { EmployeeCardOut, EmployeeOut } from "../entities/employee";
import type { DepartmentOut } from "../entities/department";
import type { EmployeeFormSubmitError } from "./employeeFormError";
import { PasswordPolicyChecklist } from "./PasswordPolicyChecklist";

const ACCESS_READ_ONLY_HINT = "Меняет системный администратор";
const HIRE_DATE_LOCK_HINTS: Record<NonNullable<EmployeeCardOut["hire_date_lock"]>, string> = {
  own_card: "Дату приёма в своей карточке меняет другой администратор",
  initial_balance: "Вместе с датой приёма заново вводят начальный остаток, у вас нет на это права",
  role: "У вас нет права менять дату приёма",
};
// Как в файле импорта (`FR-EMP-003/6`): неотрицательное, запятая или точка, два знака после неё.
const INITIAL_BALANCE_FORMAT = /^\d{1,5}([.,]\d{1,2})?$/;

type AuthType = "ldap" | "local";
type WorkScheduleType = "standard" | "shift";

/** Значения, которые собирает форма и передаёт наружу — уже в форме,
 * пригодной для тела запроса (`hire_date` как ISO-строка, а не `Dayjs`). */
export interface EmployeeFormValues {
  full_name: string;
  personnel_number: string;
  department_id: number;
  position: string;
  hire_date: string;
  /** Начальный остаток, введённый заново вместе с новой датой приёма (`FR-BAL-003/3`); `null` -
   * поля в форме не было. */
  initial_balance: string | null;
  manager_id: number | null;
  email: string;
  work_schedule_type: WorkScheduleType;
  leave_category: string | null;
  auth_type: AuthType;
  /** `initial_password` (создание) или `new_password` (правка) —
   * называть их по-разному наружу незачем, вызывающая сторона знает
   * контекст (`mode`) и раскладывает `password` по нужному полю тела
   * запроса сама. */
  password: string | null;
}

interface FormInternalValues {
  full_name: string;
  personnel_number: string;
  department_id: number;
  position: string;
  hire_date: Dayjs;
  initial_balance: string | undefined;
  manager_id: number | null | undefined;
  email: string;
  work_schedule_type: WorkScheduleType;
  leave_category: string | null | undefined;
  auth_type: AuthType;
  password: string | undefined;
}

/** Общая форма создания/правки карточки (`ui.md` «Карточка записи» —
 * просмотр и правка в одном месте, `T-M1-19`). Поля — `EmployeeCardFields`
 * + способ входа (`FR-EMP-001`); `PUT` в вызывающем коде обязан отправлять
 * ВЕСЬ этот состав (полная замена, `EmployeeUpdate`), что здесь
 * гарантируется тем, что `handleFinish` собирает значения из ОДНОЙ формы
 * целиком, а не по изменённым полям. */
export function EmployeeForm({
  mode,
  initialValues,
  departments,
  managerOptions,
  onSubmit,
}: {
  mode: "create" | "edit";
  initialValues?: EmployeeCardOut;
  departments: DepartmentOut[];
  managerOptions: EmployeeOut[];
  onSubmit: (values: EmployeeFormValues) => Promise<EmployeeFormSubmitError | null>;
}) {
  const [form] = Form.useForm<FormInternalValues>();
  const [submitting, setSubmitting] = useState(false);
  const [generalError, setGeneralError] = useState<string | null>(null);
  const [violatedCodes, setViolatedCodes] = useState<Set<string> | null>(null);
  const watchedAuthType = Form.useWatch("auth_type", form);
  const currentAuthType = watchedAuthType ?? initialValues?.auth_type ?? "ldap";

  // Пароль запрашивается при создании локального входа, и при правке —
  // только при ПЕРЕХОДЕ с LDAP на локальный: сервис отклоняет присланный
  // пароль, если способ входа остаётся локальным и без того (T-M1-34,
  // `employee_service._apply_auth_type_change`, третья ветка) — это не
  // смена способа входа, а сброс пароля, вне области этой формы.
  const showsPasswordField =
    currentAuthType === "local" && (mode === "create" || initialValues?.auth_type !== "local");

  // Право менять доступ решает сервер (`FR-EMP-001/8`), здесь только его признак. Значения
  // недоступных полей форма всё равно отправляет: `PUT` заменяет карточку целиком. Правило
  // e-mail снято: ошибку в поле, которое нельзя исправить, показывать незачем.
  const accessReadOnly = mode === "edit" && initialValues?.can_change_access === false;
  const accessHint = accessReadOnly ? ACCESS_READ_ONLY_HINT : undefined;

  // Можно ли менять дату приёма, тоже решает сервер (`FR-EMP-001/12`).
  const hireDateLock = (mode === "edit" && initialValues?.hire_date_lock) || null;

  // `FR-EMP-001/10`: дату и действующее значение присылает сервер, и только тому, кто вправе их
  // вводить. Поле пустое: число вводят осознанно, даже прежнее.
  const watchedHireDate = Form.useWatch("hire_date", form);
  const initialBalance = mode === "edit" ? (initialValues?.initial_balance ?? null) : null;
  const asksInitialBalance =
    initialBalance !== null &&
    !!watchedHireDate &&
    watchedHireDate.format("YYYY-MM-DD") !== initialValues?.hire_date;

  const handleFinish = async (values: FormInternalValues) => {
    setGeneralError(null);
    setViolatedCodes(null);
    form.setFields(
      (Object.keys(values) as (keyof FormInternalValues)[]).map((name) => ({ name, errors: [] })),
    );
    setSubmitting(true);
    const error = await onSubmit({
      full_name: values.full_name,
      personnel_number: values.personnel_number,
      department_id: values.department_id,
      position: values.position,
      hire_date: values.hire_date.format("YYYY-MM-DD"),
      initial_balance: asksInitialBalance
        ? (values.initial_balance?.trim().replace(",", ".") ?? null)
        : null,
      manager_id: values.manager_id ?? null,
      email: values.email,
      work_schedule_type: values.work_schedule_type,
      leave_category: values.leave_category ?? null,
      auth_type: values.auth_type,
      password: showsPasswordField ? (values.password ?? null) : null,
    });
    setSubmitting(false);

    if (error) {
      // Карточку тем временем изменил кто-то другой: ошибка о поле, которого в форме нет, пропала бы.
      const isHidden = (field: string) => field === "initial_balance" && !asksInitialBalance;
      const hidden = error.fieldErrors.find(({ field }) => isHidden(field));
      if (hidden) {
        setGeneralError(hidden.message);
      }
      const shown = error.fieldErrors.filter(({ field }) => !isHidden(field));
      if (shown.length > 0) {
        form.setFields(
          shown.map((fieldErrorItem) => ({
            name: fieldErrorItem.field as keyof FormInternalValues,
            errors: [fieldErrorItem.message],
          })),
        );
      }
      if (error.violatedCodes) {
        setViolatedCodes(error.violatedCodes);
      }
      if (error.generalError) {
        setGeneralError(error.generalError);
      }
    }
  };

  return (
    <Form<FormInternalValues>
      form={form}
      layout="vertical"
      onFinish={handleFinish}
      initialValues={
        initialValues
          ? {
              full_name: initialValues.full_name,
              personnel_number: initialValues.personnel_number,
              department_id: initialValues.department_id ?? undefined,
              position: initialValues.position,
              hire_date: dayjs(initialValues.hire_date),
              manager_id: initialValues.manager_id,
              email: initialValues.email,
              work_schedule_type: initialValues.work_schedule_type as WorkScheduleType,
              leave_category: initialValues.leave_category,
              auth_type: initialValues.auth_type,
            }
          : { auth_type: "ldap", work_schedule_type: "standard" }
      }
    >
      <Form.Item label="ФИО" name="full_name" rules={[{ required: true }]}>
        <Input />
      </Form.Item>
      <Form.Item label="Табельный номер" name="personnel_number" rules={[{ required: true }]}>
        <Input />
      </Form.Item>
      <Form.Item label="Подразделение" name="department_id" rules={[{ required: true }]}>
        <Select
          showSearch
          optionFilterProp="label"
          options={departments.map((department) => ({ value: department.id, label: department.name }))}
        />
      </Form.Item>
      <Form.Item label="Должность" name="position" rules={[{ required: true }]}>
        <Input />
      </Form.Item>
      <Form.Item
        label="Дата приёма"
        name="hire_date"
        rules={[{ required: true }]}
        extra={hireDateLock ? HIRE_DATE_LOCK_HINTS[hireDateLock] : undefined}
      >
        <DatePicker
          format="DD.MM.YYYY"
          style={{ width: "100%" }}
          disabled={hireDateLock !== null}
        />
      </Form.Item>
      {asksInitialBalance && (
        <Form.Item
          label={`Начальный остаток на ${formatDate(initialBalance.on_date)}`}
          name="initial_balance"
          preserve={false}
          validateFirst
          rules={[
            { required: true, whitespace: true, message: "Введите начальный остаток" },
            {
              transform: (value: string) => value.trim(),
              pattern: INITIAL_BALANCE_FORMAT,
              message: "Нужно число не меньше нуля, не больше двух знаков после запятой и пяти до неё",
            },
          ]}
          extra={`Сейчас: ${formatQuantity(initialBalance.quantity)}. Введите остаток на этот день, верный по новой дате приёма.`}
        >
          <Input inputMode="decimal" autoComplete="off" />
        </Form.Item>
      )}
      <Form.Item label="Руководитель" name="manager_id">
        <Select
          allowClear
          showSearch
          optionFilterProp="label"
          placeholder="Нет (вершина иерархии)"
          options={managerOptions
            .filter((employee) => employee.id !== initialValues?.id)
            .map((employee) => ({ value: employee.id, label: employee.full_name }))}
        />
      </Form.Item>
      <Form.Item
        label="E-mail"
        name="email"
        rules={accessReadOnly ? [] : [{ required: true, type: "email" }]}
        extra={accessHint}
      >
        <Input disabled={accessReadOnly} />
      </Form.Item>
      <Form.Item label="График работы" name="work_schedule_type" rules={[{ required: true }]}>
        <Radio.Group
          options={[
            { value: "standard", label: "Стандартный" },
            { value: "shift", label: "Сменный" },
          ]}
        />
      </Form.Item>
      <Form.Item label="Категория для расчёта" name="leave_category">
        <Input />
      </Form.Item>
      <Form.Item
        label="Способ входа"
        name="auth_type"
        rules={[{ required: true }]}
        extra={accessHint}
      >
        <Radio.Group
          disabled={accessReadOnly}
          options={[
            { value: "ldap", label: AUTH_TYPE_LABELS.ldap },
            { value: "local", label: AUTH_TYPE_LABELS.local },
          ]}
        />
      </Form.Item>

      {showsPasswordField && (
        <>
          <PasswordPolicyChecklist violatedCodes={violatedCodes} />
          <Form.Item
            label={mode === "create" ? "Первичный пароль" : "Новый пароль"}
            name="password"
            rules={[{ required: true }]}
          >
            <Input.Password autoComplete="new-password" />
          </Form.Item>
        </>
      )}

      {generalError && (
        <Alert type="error" message={generalError} showIcon style={{ marginBottom: 16 }} />
      )}

      <Form.Item>
        <Space>
          <Button type="primary" htmlType="submit" loading={submitting}>
            {mode === "create" ? "Создать" : "Сохранить"}
          </Button>
        </Space>
      </Form.Item>
    </Form>
  );
}
