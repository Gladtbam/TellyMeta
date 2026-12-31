import { tg } from '@/lib/telegram'
import type { components, paths } from './schema'

export type Schemas = components['schemas']

type Method = 'get' | 'post' | 'put' | 'patch' | 'delete'
type Operation<P extends keyof paths, M extends Method> = Exclude<paths[P][M], undefined>
type PathsWith<M extends Method> = {
  [P in keyof paths]: [Operation<P, M>] extends [never] ? never : P
}[keyof paths]
type Json<T> = T extends { content: { 'application/json': infer Body } } ? Body : never

export type ResponseOf<P extends keyof paths, M extends Method> =
  Operation<P, M> extends { responses: { 200: infer R } } ? Json<R> : never

type PathOption<O> = O extends { parameters: { path: infer X } } ? { path: X } : object
type QueryOption<O> = O extends { parameters: { query: infer X } }
  ? { query: X }
  : O extends { parameters: { query?: infer X } }
    ? { query?: X }
    : object
type BodyOption<O> = O extends { requestBody: infer B }
  ? { body: Json<B> }
  : O extends { requestBody?: infer B }
    ? { body?: Json<NonNullable<B>> }
    : object

export type Options<P extends keyof paths, M extends Method> = PathOption<Operation<P, M>> &
  QueryOption<Operation<P, M>> &
  BodyOption<Operation<P, M>> & {
    /** 附带幂等键，避免弱网重试时重复扣分或重复发码。 */
    idempotent?: boolean
    /** 将 `success: false` 作为正常结果返回，由调用方自行提示。 */
    allowFailure?: boolean
  }

/** 接口返回的业务或 HTTP 错误，`message` 可直接展示给用户。 */
export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

function buildUrl(template: string, path: object = {}, query: object = {}): string {
  const url = template.replace(/\{(\w+)\}/g, (_, key: string) =>
    encodeURIComponent(String((path as Record<string, unknown>)[key])),
  )
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== null && value !== '') params.set(key, String(value))
  }
  const search = params.toString()
  return search ? `${url}?${search}` : url
}

/**
 * 已发出但还没收到明确结果的操作：连接中断时服务器可能已经执行，
 * 用户再次点击时沿用原来的标识，服务器会返回第一次的结果而不是再执行一遍。
 */
const pendingKeys = new Map<string, string>()

/**
 * 调用后端接口。路径、参数、请求体与返回值的类型均来自后端 OpenAPI 描述，
 * 接口变更后重新执行 `npm run gen:api` 即可在编译期发现不匹配的调用。
 */
export async function call<M extends Method, P extends PathsWith<M>>(
  method: M,
  path: P,
  ...[options]: object extends Options<P, M> ? [Options<P, M>?] : [Options<P, M>]
): Promise<ResponseOf<P, M>> {
  const opts = (options ?? {}) as {
    path?: object
    query?: object
    body?: unknown
    idempotent?: boolean
    allowFailure?: boolean
  }
  const headers: Record<string, string> = { 'X-Telegram-Init-Data': tg?.initData ?? '' }
  if (opts.body !== undefined) headers['Content-Type'] = 'application/json'
  const url = buildUrl(path, opts.path, opts.query)
  const body = opts.body === undefined ? undefined : JSON.stringify(opts.body)
  const operation = `${method} ${url} ${body}`
  if (opts.idempotent) {
    const key = pendingKeys.get(operation) ?? createIdempotencyKey()
    pendingKeys.set(operation, key)
    headers['X-Idempotency-Key'] = key
  }

  let response: Response
  try {
    response = await fetch(url, { method: method.toUpperCase(), headers, body })
  } catch {
    throw new ApiError('网络连接失败，请稍后重试', 0)
  }

  const data = await response.json().catch(() => null)
  // 网关超时等 5xx 不代表操作没有执行
  if (data && response.status < 500) pendingKeys.delete(operation)
  if (!response.ok) {
    throw new ApiError(data?.message || data?.detail || `请求失败（${response.status}）`, response.status)
  }
  // 部分操作以 200 + success=false 表示业务失败，统一按错误处理
  if (data?.success === false && !opts.allowFailure) {
    throw new ApiError(data.message || '操作失败', response.status)
  }
  return data
}

function createIdempotencyKey(): string {
  return (
    window.crypto?.randomUUID?.() ??
    `${Date.now()}-${Math.random().toString(36).slice(2)}`
  )
}

/** 将任意异常转换为可展示的文案。 */
export function errorMessage(error: unknown): string {
  return error instanceof Error && error.message ? error.message : '操作失败，请稍后重试'
}
