import {
  getMyAlliances,
  joinAllianceByPageShare,
  joinAllianceShare,
  openAllianceShare,
  previewAllianceShare,
  visitAlliance
} from './api.js'
import {
  ALLIANCE_CHANGED_EVENT,
  clearCurrentAlliance,
  getCurrentAlliance,
  getCurrentAllianceId,
  setCurrentAlliance
} from './alliance-state.js'

export { ALLIANCE_CHANGED_EVENT, getCurrentAlliance, getCurrentAllianceId }

export const ALLIANCE_SHARE_READY_EVENT = 'alliance-share-ready'

const PENDING_SHARE_KEY = 'pendingAllianceShareToken'
const PENDING_PAGE_JOIN_KEY = 'pendingAlliancePageJoin'
const PENDING_PAGE_RETURN_KEY = 'pendingAlliancePageReturn'
const LOCAL_HISTORY_KEY = 'localAllianceHistory'
const PAGE_SHARE_ROUTES = new Set([
  'pages/clan/clan',
  'pages/war/war',
  'pages/war/current-detail',
  'pages/war/cwl-detail'
])

let pendingPageJoinPromise = null

export function isSkyAlliance() {
  const current = getCurrentAlliance()
  return Boolean(current && current.key === 'sky-internal')
}

function tokenExists() {
  return Boolean(uni.getStorageSync('token'))
}

function clearPendingAllianceShare(token) {
  if (!token || uni.getStorageSync(PENDING_SHARE_KEY) === token) {
    uni.removeStorageSync(PENDING_SHARE_KEY)
  }
}

function rememberAlliance(alliance, emitChange) {
  if (!alliance || !alliance.id) return null
  const previousId = getCurrentAllianceId()
  setCurrentAlliance(alliance)
  if (emitChange && Number(previousId) !== Number(alliance.id)) {
    uni.$emit(ALLIANCE_CHANGED_EVENT, alliance)
  }
  return alliance
}

export function clearAllianceContext() {
  clearCurrentAlliance()
}

function visitorAlliance(preview) {
  return {
    id: Number(preview.alliance_id),
    key: '',
    name: preview.name,
    role: 'visitor',
    role_label: '浏览',
    relationship: 'visited',
    clan_count: Number(preview.clan_count || 0),
    plan: { name: preview.plan_name || '' },
    last_visited_at: new Date().toISOString()
  }
}

function localHistory() {
  const value = uni.getStorageSync(LOCAL_HISTORY_KEY)
  return Array.isArray(value) ? value : []
}

function rememberLocalVisit(alliance) {
  if (!alliance || !alliance.id) return
  const items = localHistory().filter(item => Number(item.id) !== Number(alliance.id))
  items.unshift({ ...alliance, last_visited_at: new Date().toISOString() })
  uni.setStorageSync(LOCAL_HISTORY_KEY, items.slice(0, 50))
}

function capturePageShareReturn(options) {
  let pages = []
  try { pages = getCurrentPages() || [] } catch (e) { pages = [] }
  const page = pages[pages.length - 1]
  const route = String((page && page.route) || '').replace(/^\//, '')
  if (!PAGE_SHARE_ROUTES.has(route)) return null
  const params = Object.assign({}, (page && page.options) || {}, options || {})
  delete params.share_token
  const safeParams = {}
  Object.keys(params).forEach(key => {
    const value = params[key]
    if (value !== undefined && value !== null && typeof value !== 'object') safeParams[key] = String(value)
  })
  return { route, options: safeParams }
}

function pageShareReturnUrl(pending) {
  const options = pending && pending.options ? pending.options : {}
  const query = Object.keys(options)
    .map(key => `${encodeURIComponent(key)}=${encodeURIComponent(options[key])}`)
    .join('&')
  return `/${pending.route}${query ? `?${query}` : ''}`
}

function confirmInvitation(allianceName) {
  return new Promise(resolve => {
    uni.showModal({
      title: '加入联盟邀请',
      content: `是否以普通成员身份加入${allianceName || '该联盟'}？`,
      confirmText: '加入',
      success: result => resolve(Boolean(result.confirm)),
      fail: () => resolve(false)
    })
  })
}

export async function loadAllianceContext(preferredId, emitChange = false) {
  if (!tokenExists()) {
    const browsed = localHistory()
    const requestedId = Number(preferredId || getCurrentAllianceId())
    const current = browsed.find(item => Number(item.id) === requestedId) || browsed[0] || getCurrentAlliance()
    if (current) rememberAlliance(current, emitChange)
    return { alliances: [], browsedAlliances: browsed, hiddenAlliances: [], current: current || null, features: {} }
  }
  const response = await getMyAlliances()
  const alliances = response.alliances || []
  const browsedAlliances = response.browsed_alliances || []
  const hiddenAlliances = response.hidden_alliances || []
  const requestedId = Number(preferredId || getCurrentAllianceId())
  const available = alliances.concat(browsedAlliances)
  const current = available.find(item => Number(item.id) === requestedId) ||
    available.find(item => item.is_default) || alliances[0] || browsedAlliances[0] || null
  if (current) rememberAlliance(current, emitChange)
  else clearAllianceContext()
  return { alliances, browsedAlliances, hiddenAlliances, current, features: response.features || {} }
}

export async function selectAlliance(allianceId) {
  if (!tokenExists()) throw new Error('登录后才能切换联盟')
  const selected = await visitAlliance(Number(allianceId))
  rememberAlliance(selected, true)
  return selected
}

export function selectLocalAlliance(alliance) {
  if (!alliance || !alliance.id) throw new Error('联盟记录无效')
  rememberAlliance(alliance, true)
  rememberLocalVisit(alliance)
  return alliance
}

export async function activateSharedAlliance(options) {
  let shareToken = ''
  try { shareToken = decodeURIComponent((options && options.share_token) || '') } catch (e) { shareToken = (options && options.share_token) || '' }
  if (shareToken) {
    uni.setStorageSync(PENDING_SHARE_KEY, shareToken)
    try {
      const preview = await previewAllianceShare(shareToken)
      const publicAlliance = visitorAlliance(preview)
      rememberLocalVisit(publicAlliance)
      if (!tokenExists()) {
        rememberAlliance(publicAlliance, true)
        return { alliances: [], browsedAlliances: localHistory(), current: publicAlliance, features: {} }
      }
      const opened = await openAllianceShare(shareToken)
      if (preview.can_join && await confirmInvitation(preview.name)) {
        await joinAllianceShare(shareToken)
      }
      clearPendingAllianceShare(shareToken)
      const loaded = await loadAllianceContext(opened.alliance_id, true)
      if (loaded.current && Number(loaded.current.id) === Number(opened.alliance_id)) {
        loaded.current = await selectAlliance(opened.alliance_id)
      }
      return loaded
    } catch (error) {
      clearPendingAllianceShare(shareToken)
      throw error
    }
  }
  const value = options && Number(options.alliance_id)
  if (!value) return loadAllianceContext(null, true)
  if (!tokenExists()) {
    const pageReturn = capturePageShareReturn(options)
    uni.setStorageSync(PENDING_PAGE_JOIN_KEY, { allianceId: value })
    if (pageReturn) uni.setStorageSync(PENDING_PAGE_RETURN_KEY, pageReturn)
    uni.showToast({ title: '请登录；登录后将自动加入并打开分享页面', icon: 'none', duration: 2500 })
    uni.switchTab({ url: '/pages/settings/settings' })
    return { pendingLogin: true, alliances: [], browsedAlliances: [], current: null, features: {} }
  }

  const joined = await joinAllianceByPageShare(value)
  const loaded = await loadAllianceContext(value, true)
  if (!loaded.current || Number(loaded.current.id) !== value) {
    throw new Error('联盟已加入，但无法切换到该联盟，请稍后重试')
  }
  if (joined.needs_approval) {
    uni.showToast({ title: '你曾被移除，可从联盟菜单提交加入申请', icon: 'none', duration: 2500 })
  } else if (joined.joined) {
    uni.showToast({ title: `已加入${loaded.current.name}`, icon: 'success', duration: 1800 })
  }
  return { ...loaded, joined: Boolean(joined.joined), needsApproval: Boolean(joined.needs_approval) }
}

export async function acceptPendingAllianceShare() {
  const token = uni.getStorageSync(PENDING_SHARE_KEY)
  if (!token || !tokenExists()) return null
  // 待处理分享只消费一次，避免失效链接在每次进入管理页时重复请求和提示。
  clearPendingAllianceShare(token)
  const preview = await previewAllianceShare(token)
  const opened = await openAllianceShare(token)
  let joined = false
  if (preview.can_join && await confirmInvitation(preview.name)) {
    await joinAllianceShare(token)
    joined = true
  }
  const loaded = await loadAllianceContext(opened.alliance_id, true)
  if (loaded.current) loaded.current = await selectAlliance(opened.alliance_id)
  return { ...opened, joined, alliance: loaded.current }
}

export async function completePendingAlliancePageJoin() {
  if (!tokenExists()) return null
  const pending = uni.getStorageSync(PENDING_PAGE_JOIN_KEY)
  if (!pending || !Number(pending.allianceId)) return null
  if (pendingPageJoinPromise) return pendingPageJoinPromise

  pendingPageJoinPromise = (async () => {
    try {
      const joined = await joinAllianceByPageShare(Number(pending.allianceId))
      const loaded = await loadAllianceContext(Number(pending.allianceId), true)
      if (!loaded.current || Number(loaded.current.id) !== Number(pending.allianceId)) {
        throw new Error('加入后无法切换到分享联盟，请重试')
      }
      uni.removeStorageSync(PENDING_PAGE_JOIN_KEY)
      if (joined.needs_approval) {
        uni.showToast({ title: '你曾被移除，可从联盟菜单提交加入申请', icon: 'none', duration: 2500 })
      } else if (joined.joined) {
        uni.showToast({ title: `已加入${loaded.current.name}`, icon: 'success', duration: 1800 })
      }
      return { ...joined, alliance: loaded.current }
    } catch (error) {
      if (error && error.statusCode >= 400 && error.statusCode < 500 && error.statusCode !== 429) {
        uni.removeStorageSync(PENDING_PAGE_JOIN_KEY)
        uni.removeStorageSync(PENDING_PAGE_RETURN_KEY)
      }
      throw error
    } finally {
      pendingPageJoinPromise = null
    }
  })()
  return pendingPageJoinPromise
}

export function restorePendingAllianceShareRoute() {
  const pending = uni.getStorageSync(PENDING_PAGE_RETURN_KEY)
  if (!pending || !PAGE_SHARE_ROUTES.has(String(pending.route || ''))) return false
  uni.removeStorageSync(PENDING_PAGE_RETURN_KEY)
  const url = pageShareReturnUrl(pending)
  if (pending.route === 'pages/clan/clan' || pending.route === 'pages/war/war') {
    const app = getApp()
    if (app && app.globalData) app.globalData.pendingAllianceShareRoute = pending
    uni.switchTab({ url: `/${pending.route}` })
  } else {
    uni.navigateTo({ url })
  }
  return true
}

export function consumePendingAllianceShareRoute(route) {
  const app = getApp()
  const pending = app && app.globalData ? app.globalData.pendingAllianceShareRoute : null
  if (!pending || pending.route !== String(route || '').replace(/^\//, '')) return null
  app.globalData.pendingAllianceShareRoute = null
  return pending.options || {}
}

export async function acceptAllianceInvitation(token) {
  if (!tokenExists()) throw new Error('请先登录后接受邀请')
  const joined = await joinAllianceShare(token)
  const loaded = await loadAllianceContext(joined.alliance_id, true)
  if (loaded.current) loaded.current = await selectAlliance(joined.alliance_id)
  return { ...joined, alliance: loaded.current }
}

export function allianceQuery() {
  const id = getCurrentAllianceId()
  if (!id) return ''
  return `alliance_id=${encodeURIComponent(id)}`
}
