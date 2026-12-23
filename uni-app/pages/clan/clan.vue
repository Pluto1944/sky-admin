<template>
  <view class="clan-page">
    <TopBar title="部落" :buttons="topButtons" @onSection="switchSection" @alliance-change="onAllianceChanged" />
    <view v-if="!contextReady" class="context-loading"><text>{{ contextError || '正在加载联盟...' }}</text></view>
    <view v-else-if="activeSection === 'overview'" class="clan-overview-section">
      <view class="clan-overview-tabs">
        <view class="clan-overview-tab" :class="{ active: overviewTab === 'clans' }" @tap="switchOverviewTab('clans')">部落</view>
        <view class="clan-overview-tab" :class="{ active: overviewTab === 'members' }" @tap="switchOverviewTab('members')">成员</view>
      </view>
      <ClanOverview
        v-if="overviewTab === 'clans'"
        :key="'overview-' + activeAllianceId + '-' + allianceVersion"
        ref="overview"
        class="clan-section"
        :alliance-id="activeAllianceId"
        @open-detail="openDetail"
      />
      <ClanMembers v-else :key="'members-' + allianceVersion" ref="members" class="clan-section" :initial-clan-tag="memberClanTag" />
    </view>
    <ClanStats v-else-if="activeSection === 'stats'" :key="'stats-' + allianceVersion" class="clan-section" />
    <ClanFarm
      v-else-if="activeSection === 'farm'"
      :key="'farm-' + allianceVersion"
      ref="farm"
      class="clan-section"
      :initial-tab="farmTab"
      @tab-change="onFarmTabChange"
    />
    <ClanDetail
      v-else-if="activeSection === 'clan-detail'"
      :key="'detail-' + allianceVersion"
      ref="detail"
      class="clan-section"
      :clan-tag="selectedClanTag"
      @loaded="onDetailLoaded"
      @back-overview="backToOverview"
      @open-members="openMembers"
      @open-stats="switchSection('stats')"
      @open-farm="switchSection('farm')"
    />
  </view>
</template>

<script>
import TopBar from '@/components/TopBar.vue'
import ClanOverview from './components/ClanOverview.vue'
import ClanMembers from './components/ClanMembers.vue'
import ClanStats from './components/ClanStats.vue'
import ClanFarm from './components/ClanFarm.vue'
import ClanDetail from './components/ClanDetail.vue'
import { ALLIANCE_CHANGED_EVENT, activateSharedAlliance, allianceQuery, clearAllianceContext, consumePendingAllianceShareRoute, getCurrentAllianceId, loadAllianceContext } from '@/utils/alliance.js'

const VALID_SECTIONS = ['overview', 'members', 'stats', 'farm', 'clan-detail']

export default {
  components: { TopBar, ClanOverview, ClanMembers, ClanStats, ClanFarm, ClanDetail },
  data() {
    return { activeSection: 'overview', overviewTab: 'clans', farmTab: 'clans', selectedClanTag: '', selectedClanName: '', memberClanTag: '', activeAllianceId: getCurrentAllianceId(), allianceVersion: 0, allianceChangeHandler: null, contextReady: false, contextError: '' }
  },
  computed: {
    topButtons() {
      const active = this.activeSection === 'clan-detail' ? 'overview' : this.activeSection
      return [
        { key: 'overview', icon: '🏠', text: '概览', action: 'onSection', active: active === 'overview' },
        { key: 'stats', icon: '⚔️', text: '战营', action: 'onSection', active: active === 'stats' },
        { key: 'farm', icon: '🔄', text: '互刷', action: 'onSection', active: active === 'farm' }
      ]
    }
  },
  async onLoad(options) {
    const previousAllianceId = getCurrentAllianceId()
    let activation
    let activationFailed = false
    try {
      activation = await activateSharedAlliance(options)
    } catch (e) {
      const message = e.message || '联盟切换失败'
      uni.showToast({ title: message, icon: 'none' })
      try {
        let restored
        if (previousAllianceId) {
          restored = await loadAllianceContext(previousAllianceId, true)
          if (!restored.current || Number(restored.current.id) !== Number(previousAllianceId)) {
            clearAllianceContext()
            throw new Error('原联盟已不可访问')
          }
        } else {
          // 没有原选中联盟时，清掉失败链接可能留下的目标 ID，再加载账号默认联盟。
          clearAllianceContext()
          restored = await loadAllianceContext(null, true)
          if (!restored.current) throw new Error('没有可恢复的联盟')
        }
        activationFailed = true
        this.contextError = ''
      } catch (restoreError) {
        this.contextError = message
        return
      }
    }
    this.activeAllianceId = getCurrentAllianceId()
    this.allianceChangeHandler = this.onAllianceChanged
    uni.$on(ALLIANCE_CHANGED_EVENT, this.allianceChangeHandler)
    if (activation && activation.pendingLogin) {
      this.contextError = '登录并同意协议后会自动加入此联盟'
      return
    }
    this.applyRouteOptions(activationFailed ? {} : (options || {}))
    this.contextReady = true
  },
  onShow() {
    const pendingRoute = consumePendingAllianceShareRoute('pages/clan/clan')
    if (pendingRoute) {
      this.activeAllianceId = getCurrentAllianceId()
      this.allianceVersion += 1
      this.contextError = ''
      this.applyRouteOptions(pendingRoute)
      this.contextReady = true
    }
    if (!this.contextReady) return
    this.$nextTick(() => {
      let section = this.activeSection === 'clan-detail' ? 'detail' : this.activeSection
      if (this.activeSection === 'overview') section = this.overviewTab === 'members' ? 'members' : 'overview'
      const component = this.$refs[section]
      if (section === 'overview' && component) component.refresh()
      if (component && component.requestPageEntryRefresh) component.requestPageEntryRefresh()
    })
  },
  onUnload() {
    if (this.allianceChangeHandler) uni.$off(ALLIANCE_CHANGED_EVENT, this.allianceChangeHandler)
  },
  onShareAppMessage() { return { title: this.shareTitle(), path: this.sharePath() } },
  onShareTimeline() { return { title: this.shareTitle(), query: this.shareQuery() } },
  methods: {
    applyRouteOptions(route) {
      route = route || {}
      const requestedSection = route && route.section
      const section = VALID_SECTIONS.includes(requestedSection) ? requestedSection : 'overview'
      this.activeSection = 'overview'
      this.overviewTab = 'clans'
      this.selectedClanTag = ''
      this.selectedClanName = ''
      if (section === 'members') {
        this.overviewTab = 'members'
      } else if (section === 'overview' && route.overview_tab === 'members') {
        this.overviewTab = 'members'
      }
      this.farmTab = section === 'farm' && ['members', 'sessions'].includes(route.farm_tab)
        ? route.farm_tab
        : 'clans'
      if (section === 'clan-detail') {
        let clanTag = ''
        try { clanTag = route.clan_tag ? decodeURIComponent(route.clan_tag) : '' } catch (e) { clanTag = route.clan_tag || '' }
        if (clanTag) this.selectedClanTag = clanTag
        else this.activeSection = 'overview'
      }
      if (section !== 'clan-detail' && section !== 'members') this.activeSection = section
      if (section === 'clan-detail' && this.selectedClanTag) this.activeSection = section
    },
    onAllianceChanged(alliance) {
      const nextAllianceId = Number(alliance && alliance.id) || getCurrentAllianceId()
      if (!nextAllianceId || nextAllianceId === Number(this.activeAllianceId)) return
      this.activeAllianceId = nextAllianceId
      this.allianceVersion += 1
      this.selectedClanTag = ''
      this.selectedClanName = ''
      this.memberClanTag = ''
      this.overviewTab = 'clans'
      this.farmTab = 'clans'
      this.activeSection = 'overview'
    },
    switchSection(section) {
      if (section === 'members') {
        this.switchOverviewTab('members')
        return
      }
      if (!VALID_SECTIONS.includes(section) || section === 'clan-detail') return
      if (section !== 'overview') this.memberClanTag = ''
      this.activeSection = section
    },
    switchOverviewTab(tab) {
      if (!['clans', 'members'].includes(tab)) return
      if (tab === 'clans') this.memberClanTag = ''
      this.overviewTab = tab
      this.activeSection = 'overview'
    },
    onFarmTabChange(tab) {
      if (['clans', 'members', 'sessions'].includes(tab)) this.farmTab = tab
    },
    openDetail(clanTag) { this.selectedClanTag = clanTag; this.selectedClanName = ''; this.memberClanTag = ''; this.overviewTab = 'clans'; this.activeSection = 'clan-detail' },
    backToOverview() { this.overviewTab = 'clans'; this.activeSection = 'overview' },
    openMembers(clanTag) { this.memberClanTag = clanTag || ''; this.overviewTab = 'members'; this.activeSection = 'overview' },
    onDetailLoaded(detail) { this.selectedClanName = detail.clan_name || '' },
    shareTitle() {
      const farmTitles = { clans: '互刷部落', members: '互刷成员', sessions: '互刷场次' }
      const titles = { overview: this.overviewTab === 'members' ? '部落成员' : '部落概览', members: '部落成员', stats: '战营', farm: farmTitles[this.farmTab] || '互刷部落' }
      if (this.activeSection === 'clan-detail') return `苍穹联赛助手｜${this.selectedClanName || '部落详情'}`
      return `苍穹联赛助手｜${titles[this.activeSection] || '部落概览'}`
    },
    shareQuery() {
      const section = this.activeSection === 'members' ? 'overview' : this.activeSection
      let query = `section=${section}`
      if (section === 'overview' && this.overviewTab === 'members') query += '&overview_tab=members'
      if (this.activeSection === 'farm' && this.farmTab !== 'clans') query += `&farm_tab=${encodeURIComponent(this.farmTab)}`
      if (this.activeSection === 'clan-detail' && this.selectedClanTag) query += `&clan_tag=${encodeURIComponent(this.selectedClanTag)}`
      const alliance = allianceQuery()
      if (alliance) query += `&${alliance}`
      return query
    },
    sharePath() { return `/pages/clan/clan?${this.shareQuery()}` }
  }
}
</script>

<style>
.clan-page { height: 100vh; display: flex; flex-direction: column; background: #0f0f23; }
.clan-overview-section { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.clan-overview-tabs { display: flex; flex-shrink: 0; height: 72rpx; background: #141428; border-bottom: 1rpx solid #1a1a2e; }
.clan-overview-tab { flex: 1; display: flex; align-items: center; justify-content: center; color: #66708a; font-size: 28rpx; }
.clan-overview-tab.active { color: #4a90d9; font-weight: 600; border-bottom: 4rpx solid #4a90d9; }
.clan-section { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.context-loading { flex: 1; display: flex; align-items: center; justify-content: center; color: #69728a; font-size: 25rpx; }
</style>
