<template>
  <view class="clan-page">
    <TopBar title="部落" :buttons="topButtons" @onSection="switchSection" @alliance-change="onAllianceChanged" />
    <view v-if="!contextReady" class="context-loading"><text>正在加载联盟...</text></view>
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
    <ClanFarm v-else-if="activeSection === 'farm'" :key="'farm-' + allianceVersion" class="clan-section" />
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
import { ALLIANCE_CHANGED_EVENT, activateSharedAlliance, allianceQuery, getCurrentAllianceId } from '@/utils/alliance.js'

const VALID_SECTIONS = ['overview', 'members', 'stats', 'farm', 'clan-detail']

export default {
  components: { TopBar, ClanOverview, ClanMembers, ClanStats, ClanFarm, ClanDetail },
  data() {
    return { activeSection: 'overview', overviewTab: 'clans', selectedClanTag: '', selectedClanName: '', memberClanTag: '', activeAllianceId: getCurrentAllianceId(), allianceVersion: 0, allianceChangeHandler: null, contextReady: false }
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
    try {
      await activateSharedAlliance(options)
    } catch (e) {
      uni.showToast({ title: e.message || '联盟切换失败', icon: 'none' })
    }
    this.activeAllianceId = getCurrentAllianceId()
    this.allianceChangeHandler = this.onAllianceChanged
    uni.$on(ALLIANCE_CHANGED_EVENT, this.allianceChangeHandler)
    const route = options || {}
    const requestedSection = route.section
    const section = VALID_SECTIONS.includes(requestedSection) ? requestedSection : 'overview'
    if (section === 'members') {
      this.activeSection = 'overview'
      this.overviewTab = 'members'
    } else if (section === 'overview' && route.overview_tab === 'members') {
      this.overviewTab = 'members'
    }
    if (section === 'clan-detail') {
      const clanTag = route.clan_tag ? decodeURIComponent(route.clan_tag) : ''
      if (clanTag) this.selectedClanTag = clanTag
      else this.activeSection = 'overview'
    }
    if (section !== 'clan-detail' && section !== 'members') this.activeSection = section
    if (section === 'clan-detail' && this.selectedClanTag) this.activeSection = section
    this.contextReady = true
  },
  onShow() {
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
    onAllianceChanged(alliance) {
      const nextAllianceId = Number(alliance && alliance.id) || getCurrentAllianceId()
      if (!nextAllianceId || nextAllianceId === Number(this.activeAllianceId)) return
      this.activeAllianceId = nextAllianceId
      this.allianceVersion += 1
      this.selectedClanTag = ''
      this.selectedClanName = ''
      this.memberClanTag = ''
      this.overviewTab = 'clans'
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
    openDetail(clanTag) { this.selectedClanTag = clanTag; this.selectedClanName = ''; this.memberClanTag = ''; this.overviewTab = 'clans'; this.activeSection = 'clan-detail' },
    backToOverview() { this.overviewTab = 'clans'; this.activeSection = 'overview' },
    openMembers(clanTag) { this.memberClanTag = clanTag || ''; this.overviewTab = 'members'; this.activeSection = 'overview' },
    onDetailLoaded(detail) { this.selectedClanName = detail.clan_name || '' },
    shareTitle() {
      const titles = { overview: this.overviewTab === 'members' ? '部落成员' : '部落概览', members: '部落成员', stats: '战营', farm: '互刷部落' }
      if (this.activeSection === 'clan-detail') return `苍穹联赛助手｜${this.selectedClanName || '部落详情'}`
      return `苍穹联赛助手｜${titles[this.activeSection] || '部落概览'}`
    },
    shareQuery() {
      const section = this.activeSection === 'members' ? 'overview' : this.activeSection
      let query = `section=${section}`
      if (section === 'overview' && this.overviewTab === 'members') query += '&overview_tab=members'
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
