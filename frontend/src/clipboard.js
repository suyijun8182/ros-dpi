/** 复制文本，返回是否真的复制成功。
 *  用 http://内网IP 打开时浏览器不提供 navigator.clipboard，退回到隐藏文本框 + execCommand。 */
export async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try { await navigator.clipboard.writeText(text); return true } catch (e) { /* 权限被拒，走下面的退路 */ }
  }
  const focused = document.activeElement
  const el = document.createElement('textarea')
  el.value = text
  el.setAttribute('readonly', '')
  el.style.cssText = 'position:fixed;top:0;left:0;opacity:0'
  document.body.appendChild(el)
  el.select()
  let ok = false
  try { ok = document.execCommand('copy') } catch (e) { /* 当作没复制成功 */ }
  el.remove()
  focused?.focus?.({ preventScroll: true })
  return ok
}
