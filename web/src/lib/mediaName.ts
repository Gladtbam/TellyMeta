/** 媒体账号用户名的填写规则，与后端 `normalize_media_name` 一致；最终以后端为准。 */
export const MEDIA_NAME_RULE = '2 到 32 个字符，可用中文、字母、数字和 _ -，开头和结尾不能是符号。'

/** 全角字母与数字按半角处理。 */
export const normalizeMediaName = (value: string) => value.normalize('NFKC').trim()

/** 返回不符合要求的原因，空字符串表示可以使用；是否重名由后端检查。 */
export function checkMediaName(value: string): string {
  const name = normalizeMediaName(value)
  if (!name) return '请填写用户名'
  const { length } = [...name]
  if (length < 2 || length > 32) return '用户名需要 2 到 32 个字符'
  if (/\s/.test(name)) return '用户名不能有空格'
  if (!/^[\p{L}\p{Nd}_-]+$/u.test(name)) return '只能使用中文、字母、数字和 _ -'
  if (!/^[\p{L}\p{Nd}].*[\p{L}\p{Nd}]$/u.test(name)) return '开头和结尾不能是 _ -'
  return ''
}
