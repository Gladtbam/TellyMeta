/** 各 WebApp 页面共用的主题适配、文本转义与接口错误解析工具。 */

const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/**
 * 转义写入 HTML 正文或带引号属性值的外部文本；名称、标题、错误信息等一律视为不可信。
 * @param {*} value 任意值，``null``/``undefined`` 视为空字符串。
 * @returns {string} 可安全拼入 ``innerHTML`` 的文本。
 */
function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => HTML_ESCAPES[ch]);
}

/** 将 Telegram 客户端主题色同步为页面 CSS 变量，并在切换主题时更新。 */
function bindTelegramTheme(tg) {
    const apply = () => {
        for (const [key, value] of Object.entries(tg.themeParams || {})) {
            if (value) {
                document.documentElement.style.setProperty(`--tg-theme-${key.replaceAll('_', '-')}`, value);
            }
        }
    };
    apply();
    tg.onEvent('themeChanged', apply);
}

/**
 * 从失败响应中提取可读错误信息；响应体不是 JSON（如网关错误页）时返回兜底文案。
 * @param {Response} res 非 2xx 响应。
 * @param {string} fallback 兜底文案。
 * @returns {Promise<string>}
 */
async function readApiError(res, fallback) {
    const body = await res.json().catch(() => null);
    return body?.message || body?.detail || fallback;
}

/**
 * 在容器中显示加载失败提示。
 * @param {HTMLElement|null} container 目标容器。
 * @param {string} message 错误信息。
 */
function showLoadError(container, message) {
    if (!container) return;
    const el = document.createElement('div');
    el.className = 'loader';
    el.style.color = 'var(--destructive-text-color)';
    el.textContent = message;
    container.replaceChildren(el);
}
