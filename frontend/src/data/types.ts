/** 工作台的记录、分页结果与操作回执。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  hold?: { action: string; source: string; match_field: string; source_status: string; message: string } | null
  metrics: string[]
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type HandlingReceipt = {
  receipt_id: string
  request_key?: string | null
  delivery_id?: string | null
  parent_receipt_id?: string | null
  scope?: string
  operation?: string
  record_kind?: string | null
  target_module?: string | null
  target_id?: number | null
  target_no?: string | null
  action?: string | null
  from_status?: string | null
  to_status?: string | null
  status?: string
  request?: Record<string, unknown>
  result?: Record<string, unknown>
  error?: string | null
  created_at?: string
  [key: string]: unknown
}

export type ActionResult = {
  ok: boolean
  message: string
  entry?: EntryRow | null
  receipt?: HandlingReceipt | null
  transaction?: HandlingReceipt | null
  receipt_id?: string | null
  original_receipt_id?: string | null
  replayed?: boolean
  conflict?: Record<string, unknown> | null
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}
