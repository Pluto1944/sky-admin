<template>
  <view class="check-in-container">
    <view class="inner-tab-bar">
      <view class="inner-tab" :class="{ active: activeView === 'arrival' }" @tap="setActiveView('arrival')">集结检查</view>
      <view class="inner-tab" :class="{ active: activeView === 'attack' }" @tap="setActiveView('attack')">出刀提醒</view>
    </view>

    <view v-if="activeView === 'arrival'" class="arrival-pane">
      <view v-if="arrivalLoading && !arrivalTeams.length && !arrivalDetail" class="state-box"><text class="state-text">加载集结检查...</text></view>
      <view v-else-if="arrivalError && !arrivalTeams.length && !arrivalDetail" class="state-box">
        <text class="error-text">{{ arrivalError }}</text>
        <text class="retry-btn" @tap="fetchArrivalData">点击重试</text>
      </view>
      <scroll-view v-else scroll-y class="content-scroll">
        <view class="content-inner">
          <template v-if="arrivalDetail">
            <view class="detail-back" @tap="closeArrivalDetail"><text class="detail-back-icon">‹</text><text>返回全部部落</text></view>
            <view class="summary-card">
              <view class="summary-heading">
                <text class="category-badge" :class="'category-' + arrivalDetail.category">{{ categoryLabel(arrivalDetail.category) }}</text>
                <text class="arrival-detail-title">{{ arrivalDetail.team_name || arrivalDetail.team_alias }}</text>
                <text class="team-alias">{{ arrivalDetail.team_alias }}</text>
              </view>
              <view class="arrival-team-meta arrival-detail-meta">
                <view class="arrival-meta-line"><text class="arrival-meta-label">标签</text><text class="clan-tag-copy" @tap.stop="copyClanTag(arrivalDetail.clan_tag)">{{ arrivalDetail.clan_tag || '-' }}</text></view>
                <view class="arrival-meta-line"><text class="arrival-meta-label">首领</text><text class="arrival-meta-value">{{ arrivalDetail.leader_name || '-' }}</text></view>
                <view class="arrival-meta-line"><text class="arrival-meta-label">管理</text><text class="arrival-meta-value">{{ arrivalDetail.manager_names || '-' }}</text></view>
              </view>
              <view class="summary-metrics">
                <view class="summary-metric"><text class="metric-number">{{ arrivalDetail.official_count || 0 }}</text><text class="metric-label">正式名单</text></view>
                <view class="summary-metric"><text class="metric-number success-number">{{ arrivalDetail.present_count || 0 }}</text><text class="metric-label">已到位</text></view>
                <view class="summary-metric"><text class="metric-number missing-number">{{ arrivalDetail.missing_count || 0 }}</text><text class="metric-label">未到位</text></view>
                <view class="summary-metric"><text class="metric-number substitute-number">{{ arrivalDetail.substitute_present_count || 0 }}/{{ arrivalDetail.substitute_count || 0 }}</text><text class="metric-label">替补到位</text></view>
                <view class="summary-metric"><text class="metric-number extra-number">{{ arrivalDetail.extra_count || 0 }}</text><text class="metric-label">额外成员</text></view>
              </view>
              <text class="updated-at">{{ assemblyStatusLabel(arrivalDetail.status) }}{{ arrivalDetail.updated_at ? ' · 更新于 ' + formatTime(arrivalDetail.updated_at) : '' }}</text>
            </view>
            <view v-if="arrivalError || arrivalDetail.error" class="cache-warning">{{ arrivalError || arrivalDetail.error }}（已保留最近成功数据）</view>
            <view class="member-list-card">
              <view class="member-list-header"><text class="arrival-name-col">昵称</text><text class="arrival-role-col">职位</text><text class="arrival-th-col">大本</text></view>
              <view v-if="!arrivalMembers.length" class="arrival-empty">暂无可展示的成员核对结果</view>
              <view v-for="(member, index) in arrivalMembers" :key="index" class="arrival-member-row" :class="'arrival-' + member.status">
                <view class="arrival-name-col arrival-name-wrap"><text class="arrival-dot"></text><text class="arrival-member-name">{{ member.name }}</text><text v-if="arrivalMemberStatusLabel(member.status)" class="arrival-status-label">{{ arrivalMemberStatusLabel(member.status) }}</text></view>
                <text class="arrival-role-col">{{ roleLabel(member.role) }}</text>
                <text class="arrival-th-col">{{ member.town_hall_level ? 'TH' + member.town_hall_level : '-' }}</text>
              </view>
            </view>
          </template>
          <template v-else>
            <view class="summary-card">
              <view class="summary-heading"><text class="summary-title">联赛集结</text><text class="summary-period">{{ arrivalPeriodLabel }}</text></view>
              <view class="summary-metrics">
                <view class="summary-metric"><text class="metric-number">{{ arrivalSummary.team_count || 0 }}</text><text class="metric-label">全部队伍</text></view>
                <view class="summary-metric"><text class="metric-number">{{ arrivalSummary.checked_team_count || 0 }}</text><text class="metric-label">已检查</text></view>
                <view class="summary-metric"><text class="metric-number missing-number">{{ arrivalSummary.missing_count || 0 }}</text><text class="metric-label">未到位</text></view>
                <view class="summary-metric"><text class="metric-number substitute-number">{{ arrivalSummary.substitute_present_count || 0 }}/{{ arrivalSummary.substitute_count || 0 }}</text><text class="metric-label">替补到位</text></view>
                <view class="summary-metric"><text class="metric-number extra-number">{{ arrivalSummary.extra_count || 0 }}</text><text class="metric-label">额外成员</text></view>
              </view>
              <text v-if="arrivalUpdatedAt" class="updated-at">数据更新于 {{ formatTime(arrivalUpdatedAt) }}</text>
            </view>
            <view v-if="arrivalStatus === 'waiting_roster'" class="cache-warning">等待当月正式名单快照，成功后会自动开始集结检查</view>
            <view v-if="arrivalError" class="cache-warning">{{ arrivalError }}（已保留当前页面数据）</view>
            <view v-if="!arrivalTeams.length" class="empty-card"><text class="empty-title">暂无当月联赛部落</text></view>
            <view v-for="team in arrivalTeams" :key="team.clan_tag" class="team-card arrival-team-card" @tap="openArrivalDetail(team)">
              <view class="team-header">
                <view class="team-identity">
                  <text class="category-badge" :class="'category-' + team.category">{{ categoryLabel(team.category) }}</text>
                  <text class="team-name">{{ team.team_name || team.team_alias }}</text>
                  <text class="team-alias">{{ team.team_alias }}</text>
                </view>
                <text class="arrival-arrow">›</text>
              </view>
              <view class="arrival-team-meta">
                <view class="arrival-meta-line"><text class="arrival-meta-label">标签</text><text class="clan-tag-copy" @tap.stop="copyClanTag(team.clan_tag)">{{ team.clan_tag || '-' }}</text></view>
                <view class="arrival-meta-line"><text class="arrival-meta-label">首领</text><text class="arrival-meta-value">{{ team.leader_name || '-' }}</text></view>
                <view class="arrival-meta-line"><text class="arrival-meta-label">管理</text><text class="arrival-meta-value">{{ team.manager_names || '-' }}</text></view>
              </view>
              <view class="arrival-card-body">
                <view class="arrival-count"><text class="arrival-count-number">{{ team.official_count || 0 }}</text><text>正式</text></view>
                <view class="arrival-count"><text class="arrival-count-number success-number">{{ team.present_count || 0 }}</text><text>到位</text></view>
                <view class="arrival-count"><text class="arrival-count-number missing-number">{{ team.missing_count || 0 }}</text><text>未到</text></view>
                <view class="arrival-count"><text class="arrival-count-number substitute-number">{{ team.substitute_present_count || 0 }}/{{ team.substitute_count || 0 }}</text><text>替补</text></view>
                <view class="arrival-count"><text class="arrival-count-number extra-number">{{ team.extra_count || 0 }}</text><text>额外</text></view>
              </view>
              <view class="arrival-card-footer"><text>{{ assemblyStatusLabel(team.status) }}</text><text>{{ team.updated_at ? formatTime(team.updated_at) : '等待首次检查' }}</text></view>
              <view v-if="team.error" class="team-warning">{{ team.error }}</view>
            </view>
          </template>
          <view class="bottom-space"></view>
        </view>
      </scroll-view>
    </view>

    <view v-else class="attack-pane">
      <view v-if="loading" class="state-box"><text class="state-text">加载出刀提醒...</text></view>
      <view v-else-if="loadError && !teams.length" class="state-box">
        <text class="error-text">{{ loadError }}</text>
        <text class="retry-btn" @tap="fetchData">点击重试</text>
      </view>
      <scroll-view v-else scroll-y class="content-scroll">
        <view class="content-inner">
          <view class="summary-card">
            <view class="summary-heading">
              <text class="summary-title">当前战斗日</text>
              <text class="summary-period">{{ periodLabel }}</text>
            </view>
            <view class="summary-metrics">
              <view class="summary-metric"><text class="metric-number">{{ summary.active_team_count || 0 }}</text><text class="metric-label">战斗中</text></view>
              <view class="summary-metric"><text class="metric-number warning-number">{{ summary.pending_attack_count || 0 }}</text><text class="metric-label">未出刀</text></view>
              <view class="summary-metric"><text class="metric-number">{{ summary.preparation_team_count || 0 }}</text><text class="metric-label">准备中</text></view>
              <view class="summary-metric"><text class="metric-number">{{ summary.team_count || 0 }}</text><text class="metric-label">全部队伍</text></view>
            </view>
            <text v-if="updatedAt" class="updated-at">数据更新于 {{ formatTime(updatedAt) }}</text>
          </view>

          <view v-if="loadError" class="cache-warning">{{ loadError }}（已保留当前页面数据）</view>
          <view v-if="!displayTeams.length" class="empty-card">
            <text class="empty-title">暂无当月联赛部落</text>
          </view>

          <view v-for="team in displayTeams" :key="team.clan_tag" class="team-card" :class="{ collapsed: isTeamCollapsed(team) }">
            <view class="team-header">
              <view class="team-identity">
                <text class="category-badge" :class="'category-' + team.category">{{ categoryLabel(team.category) }}</text>
                <text class="team-name">{{ team.team_name || team.team_alias }}</text>
                <text class="team-alias">{{ team.team_alias }}</text>
              </view>
              <view class="team-header-actions">
                <text class="countdown" :class="team.status === 'in_war' ? urgencyClass(team.end_time) : 'inactive'">{{ teamHeaderStatus(team) }}</text>
                <text class="collapse-btn" @tap.stop="toggleTeam(team)">{{ isTeamCollapsed(team) ? '展开⌄' : '收起⌃' }}</text>
              </view>
            </view>

            <template v-if="!isTeamCollapsed(team)">
              <template v-if="team.status === 'in_war'">
                <view class="match-row">
                  <text>第{{ team.round || '-' }}场</text>
                  <text class="opponent">VS {{ team.opponent ? team.opponent.name : '-' }}</text>
                  <text class="attack-progress">{{ team.attacked_count || 0 }}/{{ team.team_size || 0 }}已出刀</text>
                </view>

                <view v-if="team.pending_count" class="pending-section">
                  <view class="pending-title-row">
                    <text class="pending-title">未出刀成员</text>
                    <text class="pending-count">{{ team.pending_count }}人</text>
                  </view>
                  <view v-for="member in team.pending_members" :key="member.player_tag" class="member-row">
                    <text class="member-position">{{ member.position }}</text>
                    <text class="member-name">{{ member.name }}</text>
                    <text class="member-th">TH{{ member.town_hall_level || '-' }}</text>
                    <text class="member-tag">{{ member.player_tag }}</text>
                  </view>
                </view>
                <view v-else class="all-attacked">全员已出刀</view>
              </template>
              <view v-else class="team-status-placeholder">{{ teamStatusPlaceholder(team.status) }}</view>
              <view v-if="team.missed_rounds && team.missed_rounds.length" class="missed-history-section">
                <view class="missed-history-title-row">
                  <text class="missed-history-title">已结束场次漏刀</text>
                  <text class="missed-history-total">{{ historyMissedCount(team) }}人次</text>
                </view>
                <view v-for="round in team.missed_rounds" :key="round.round" class="missed-history-round">
                  <view class="missed-history-round-title">
                    <text>第{{ round.round }}场</text>
                    <text class="missed-history-opponent">VS {{ round.opponent ? round.opponent.name : '-' }}</text>
                    <text class="missed-history-count">{{ round.missed_count }}人</text>
                  </view>
                  <view v-for="member in round.missed_members" :key="member.player_tag" class="missed-member-row">
                    <text class="missed-member-position">{{ member.position }}</text>
                    <text class="missed-member-name">{{ member.name }}</text>
                    <text class="missed-member-th">TH{{ member.town_hall_level || '-' }}</text>
                    <text class="missed-member-tag">{{ member.player_tag }}</text>
                  </view>
                </view>
              </view>
              <view v-if="team.error" class="team-warning">{{ team.error }}（已保留最近数据）</view>
            </template>
          </view>

          <view v-if="teams.length" class="status-footer">{{ nonActiveSummary }}</view>
          <view class="bottom-space"></view>
        </view>
      </scroll-view>
    </view>
  </view>
</template>

<script>
import { getCwlAssembly, getCwlAssemblyDetail, getCwlCheckIn } from '@/utils/api.js'

const CACHE_REFRESH_INTERVAL_MS = 60 * 1000

export default {
  name: 'CwlCheckIn',
  props: {
    initialView: { type: String, default: 'attack' }
  },
  data() {
    return {
      activeView: 'attack',
      loading: true,
      loadError: '',
      period: '',
      updatedAt: '',
      summary: {},
      teams: [],
      collapsedTeams: {},
      arrivalLoading: false,
      arrivalError: '',
      arrivalPeriod: '',
      arrivalStatus: '',
      arrivalUpdatedAt: '',
      arrivalSummary: {},
      arrivalTeams: [],
      arrivalDetail: null,
      nowMs: Date.now(),
      clockTimer: null,
      refreshTimer: null
    }
  },
  computed: {
    displayTeams() {
      return this.teams
        .slice()
        .sort((left, right) => {
          const leftIndex = left.team_index == null ? Number.MAX_SAFE_INTEGER : Number(left.team_index)
          const rightIndex = right.team_index == null ? Number.MAX_SAFE_INTEGER : Number(right.team_index)
          return leftIndex - rightIndex
        })
    },
    periodLabel() { return this.period ? `${this.period.slice(0, 4)}年${Number(this.period.slice(5))}月` : '-' },
    arrivalPeriodLabel() { return this.arrivalPeriod ? `${this.arrivalPeriod.slice(0, 4)}年${Number(this.arrivalPeriod.slice(5))}月` : '-' },
    arrivalMembers() {
      if (!this.arrivalDetail) return []
      return []
        .concat(this.arrivalDetail.missing_members || [])
        .concat(this.arrivalDetail.substitute_missing_members || [])
        .concat(this.arrivalDetail.substitute_present_members || [])
        .concat(this.arrivalDetail.extra_members || [])
        .concat(this.arrivalDetail.present_members || [])
    },
    statusCounts() {
      return this.teams.reduce((result, team) => {
        result[team.status] = (result[team.status] || 0) + 1
        return result
      }, {})
    },
    nonActiveSummary() {
      const parts = []
      if (this.statusCounts.preparation) parts.push(`准备中 ${this.statusCounts.preparation}队`)
      if (this.statusCounts.waiting) parts.push(`等待开启 ${this.statusCounts.waiting}队`)
      if (this.statusCounts.ended) parts.push(`已结束 ${this.statusCounts.ended}队`)
      if (this.statusCounts.error) parts.push(`数据异常 ${this.statusCounts.error}队`)
      return parts.length ? parts.join(' · ') : '暂无其他队伍状态'
    }
  },
  mounted() {
    this.activeView = this.initialView === 'arrival' ? 'arrival' : 'attack'
    this.fetchData()
    this.startTimers()
  },
  beforeDestroy() { this.stopTimers() },
  methods: {
    isTeamCollapsed(team) { return Boolean(this.collapsedTeams[team.clan_tag]) },
    toggleTeam(team) {
      const clanTag = team.clan_tag
      if (!clanTag) return
      this.$set(this.collapsedTeams, clanTag, !this.isTeamCollapsed(team))
    },
    historyMissedCount(team) {
      return (team.missed_rounds || []).reduce((total, round) => total + Number(round.missed_count || 0), 0)
    },
    setActiveView(view) {
      this.activeView = view
      this.$emit('view-change', view)
      if (view === 'arrival' && !this.arrivalTeams.length) this.fetchArrivalData()
    },
    async fetchData() {
      if (this.activeView === 'arrival') return this.fetchArrivalData()
      if (!this.teams.length) this.loading = true
      this.loadError = ''
      try {
        const res = await getCwlCheckIn()
        this.period = res.period || ''
        this.updatedAt = res.updated_at || ''
        this.summary = res.summary || {}
        this.teams = res.teams || []
      } catch (e) {
        this.loadError = e.message || '出刀提醒加载失败'
      } finally { this.loading = false }
    },
    async fetchArrivalData() {
      if (!this.arrivalTeams.length && !this.arrivalDetail) this.arrivalLoading = true
      this.arrivalError = ''
      try {
        if (this.arrivalDetail && this.arrivalDetail.clan_tag) {
          this.arrivalDetail = await getCwlAssemblyDetail(this.arrivalDetail.clan_tag)
        } else {
          const res = await getCwlAssembly()
          this.arrivalPeriod = res.period || ''
          this.arrivalStatus = res.status || ''
          this.arrivalUpdatedAt = res.updated_at || ''
          this.arrivalSummary = res.summary || {}
          this.arrivalTeams = res.teams || []
        }
      } catch (e) {
        this.arrivalError = e.message || '集结检查加载失败'
      } finally { this.arrivalLoading = false }
    },
    async openArrivalDetail(team) {
      this.arrivalLoading = true
      this.arrivalError = ''
      try { this.arrivalDetail = await getCwlAssemblyDetail(team.clan_tag) } catch (e) {
        this.arrivalError = e.message || '集结详情加载失败'
      } finally { this.arrivalLoading = false }
    },
    closeArrivalDetail() {
      this.arrivalDetail = null
      this.fetchArrivalData()
    },
    copyClanTag(tag) {
      if (!tag) return
      uni.setClipboardData({
        data: tag,
        success: () => uni.showToast({ title: '部落标签已复制', icon: 'none' }),
        fail: () => uni.showToast({ title: '复制失败，请稍后重试', icon: 'none' })
      })
    },
    startTimers() {
      this.stopTimers()
      this.nowMs = Date.now()
      this.clockTimer = setInterval(() => { this.nowMs = Date.now() }, 1000)
      this.refreshTimer = setInterval(() => { this.fetchData() }, CACHE_REFRESH_INTERVAL_MS)
    },
    stopTimers() {
      if (this.clockTimer) clearInterval(this.clockTimer)
      if (this.refreshTimer) clearInterval(this.refreshTimer)
      this.clockTimer = null
      this.refreshTimer = null
    },
    parseTime(value) {
      if (!value) return null
      const text = String(value)
      const match = text.match(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})/)
      if (match) return new Date(`${match[1]}-${match[2]}-${match[3]}T${match[4]}:${match[5]}:${match[6]}Z`)
      const date = new Date(text.replace('+00:00', 'Z'))
      return isNaN(date.getTime()) ? null : date
    },
    formatTime(value) {
      const date = this.parseTime(value)
      if (!date) return '-'
      const pad = number => String(number).padStart(2, '0')
      return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
    },
    remainingSeconds(value) {
      const date = this.parseTime(value)
      return date ? Math.max(0, Math.floor((date.getTime() - this.nowMs) / 1000)) : null
    },
    countdownLabel(value) {
      const seconds = this.remainingSeconds(value)
      if (seconds == null) return '结束时间未知'
      if (seconds <= 0) return '即将结束'
      const hours = Math.floor(seconds / 3600)
      const minutes = Math.floor((seconds % 3600) / 60)
      return `剩余 ${hours}小时${minutes}分`
    },
    teamHeaderStatus(team) {
      if (team.status === 'in_war') return this.countdownLabel(team.end_time)
      return {
        preparation: '准备中',
        waiting: '等待开启',
        ended: '已结束',
        error: '数据异常'
      }[team.status] || '等待开启'
    },
    teamStatusPlaceholder(status) {
      return {
        preparation: '当前处于准备日，战斗日开始后显示未出刀成员',
        waiting: '当前联赛尚未开启',
        ended: '本月联赛已结束',
        error: '当前联赛数据暂不可用'
      }[status] || '当前联赛尚未开启'
    },
    urgencyClass(value) {
      const seconds = this.remainingSeconds(value)
      if (seconds == null) return ''
      if (seconds <= 2 * 3600) return 'urgent'
      if (seconds <= 6 * 3600) return 'warning'
      return ''
    },
    categoryLabel(category) { return category === 'shell' ? '壳子' : '实战' },
    roleLabel(role) {
      return { leader: '首领', coLeader: '副首领', admin: '长老', member: '成员' }[role] || '-'
    },
    arrivalMemberStatusLabel(status) {
      return { substitute_present: '替补已到', substitute_missing: '替补未到' }[status] || ''
    },
    assemblyStatusLabel(status) {
      return { checking: '检查中', started: '联赛已开启 · 已冻结', cutoff: '截止时未开启 · 已冻结', error: '同步异常', waiting_check: '等待首次检查' }[status] || '等待检查'
    }
  }
}
</script>

<style>
:host { width: 100%; height: 0; min-height: 0; flex: 1; display: block; }
.check-in-container { width: 100%; height: 100%; min-height: 0; display: flex; flex-direction: column; background: #0f0f23; color: #d8dce8; }
.inner-tab-bar { flex-shrink: 0; height: 72rpx; display: flex; border-bottom: 1rpx solid #1a1a2e; background: #141428; }
.inner-tab { flex: 1; display: flex; align-items: center; justify-content: center; box-sizing: border-box; color: #66708a; font-size: 28rpx; border-bottom: 4rpx solid transparent; }
.inner-tab.active { color: #5fa8ff; border-bottom-color: #4a90d9; font-weight: 600; }
.state-box { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; }
.attack-pane, .arrival-pane { flex: 1; min-height: 0; display: flex; flex-direction: column; }.content-scroll { flex: 1; height: 0; }.content-inner { padding: 20rpx 24rpx 0; }
.state-text { color: #8890a0; font-size: 28rpx; }.error-text { margin: 0 32rpx 20rpx; color: #e17055; font-size: 26rpx; text-align: center; }.retry-btn { color: #5fa8ff; font-size: 26rpx; }
.summary-card, .team-card, .empty-card { margin-bottom: 20rpx; border: 1rpx solid #2a2a4a; border-radius: 14rpx; background: #18182d; }
.summary-card { padding: 20rpx; }.summary-heading { display: flex; align-items: center; }.summary-title { color: #fff; font-size: 29rpx; font-weight: 600; }.summary-period { margin-left: auto; color: #74b9ff; font-size: 23rpx; }
.summary-metrics { margin-top: 20rpx; display: flex; }.summary-metric { min-width: 0; flex: 1; display: flex; flex-direction: column; align-items: center; }.metric-number { color: #f0f0f5; font-size: 34rpx; font-weight: 600; }.warning-number { color: #fdcb6e; }.success-number { color: #55c99b !important; }.missing-number { color: #ff7675 !important; }.substitute-number { color: #fdcb6e !important; }.extra-number { color: #55c99b !important; }.metric-label { margin-top: 5rpx; color: #747c91; font-size: 20rpx; white-space: nowrap; }.updated-at { display: block; margin-top: 18rpx; color: #596178; font-size: 20rpx; text-align: center; }
.cache-warning, .team-warning { padding: 12rpx 15rpx; border-radius: 8rpx; color: #fdcb6e; background: rgba(253,203,110,.1); font-size: 21rpx; line-height: 1.5; }.cache-warning { margin-bottom: 18rpx; }.team-warning { margin: 0 18rpx 16rpx; }
.empty-card { padding: 80rpx 20rpx; display: flex; flex-direction: column; align-items: center; }.empty-title { color: #aab4c8; font-size: 27rpx; }.empty-hint { margin-top: 12rpx; color: #66708a; font-size: 22rpx; }
.team-card { overflow: hidden; }.team-card.collapsed .team-header { border-bottom: 0; }.team-header { min-height: 76rpx; padding: 14rpx 18rpx; display: flex; align-items: center; box-sizing: border-box; border-bottom: 1rpx solid #282844; }.team-identity { min-width: 0; display: flex; align-items: center; }.category-badge { flex-shrink: 0; margin-right: 10rpx; padding: 3rpx 9rpx; border-radius: 6rpx; color: #9fc9ff; background: rgba(74,144,217,.18); font-size: 20rpx; }.category-shell { color: #d9b8ff; background: rgba(162,111,212,.16); }.team-name { max-width: 230rpx; overflow: hidden; color: #f0f0f5; font-size: 27rpx; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }.team-alias { flex-shrink: 0; margin-left: 8rpx; color: #66708a; font-size: 20rpx; }.team-header-actions { margin-left: auto; flex-shrink: 0; display: flex; align-items: center; }.countdown { flex-shrink: 0; color: #74b9ff; font-size: 22rpx; }.countdown.inactive { color: #8d95a8; }.countdown.warning { color: #fdcb6e; }.countdown.urgent { color: #ff7675; font-weight: 600; }.collapse-btn { margin-left: 12rpx; padding: 9rpx 6rpx 9rpx 12rpx; color: #8d95a8; font-size: 21rpx; }
.match-row { padding: 16rpx 18rpx; display: flex; align-items: center; color: #8d95a8; font-size: 22rpx; }.opponent { margin-left: 18rpx; color: #d8dce8; }.attack-progress { margin-left: auto; color: #74b9ff; }
.pending-section { margin: 0 18rpx 18rpx; overflow: hidden; border: 1rpx solid rgba(255,118,117,.36); border-radius: 9rpx; }.pending-title-row { padding: 12rpx 14rpx; display: flex; align-items: center; background: rgba(255,118,117,.10); }.pending-title { color: #ff9b97; font-size: 23rpx; }.pending-count { margin-left: auto; color: #ff7675; font-size: 22rpx; font-weight: 600; }.member-row { min-height: 62rpx; padding: 8rpx 14rpx; display: flex; align-items: center; box-sizing: border-box; border-top: 1rpx solid rgba(255,118,117,.18); background: rgba(255,118,117,.06); }.member-position { width: 44rpx; color: #ff8a86; font-size: 22rpx; font-weight: 600; }.member-name { min-width: 0; flex: 1; overflow: hidden; color: #ff7675; font-size: 24rpx; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }.member-th { margin-left: 10rpx; color: #ffaaa7; font-size: 21rpx; }.member-tag { margin-left: 10rpx; color: #a86569; font-size: 19rpx; }.all-attacked { margin: 0 18rpx 18rpx; padding: 18rpx; border-radius: 9rpx; color: #00b894; background: rgba(0,184,148,.08); font-size: 24rpx; text-align: center; }
.missed-history-section { margin: 0 18rpx 18rpx; overflow: hidden; border: 1rpx solid #30304a; border-radius: 9rpx; background: #15152a; }.missed-history-title-row { padding: 12rpx 14rpx; display: flex; align-items: center; background: #202037; }.missed-history-title { color: #aab4c8; font-size: 23rpx; }.missed-history-total { margin-left: auto; color: #7d8498; font-size: 21rpx; }.missed-history-round { border-top: 1rpx solid #292943; }.missed-history-round-title { min-height: 56rpx; padding: 8rpx 14rpx; display: flex; align-items: center; box-sizing: border-box; color: #8d95a8; font-size: 21rpx; }.missed-history-opponent { min-width: 0; margin-left: 16rpx; overflow: hidden; color: #aab4c8; text-overflow: ellipsis; white-space: nowrap; }.missed-history-count { margin-left: auto; padding-left: 12rpx; flex-shrink: 0; color: #8d95a8; }.missed-member-row { min-height: 58rpx; padding: 7rpx 14rpx; display: flex; align-items: center; box-sizing: border-box; border-top: 1rpx solid #252540; color: #8d95a8; background: #18182d; }.missed-member-position { width: 44rpx; color: #747c91; font-size: 21rpx; }.missed-member-name { min-width: 0; flex: 1; overflow: hidden; color: #c1c7d3; font-size: 23rpx; text-overflow: ellipsis; white-space: nowrap; }.missed-member-th { margin-left: 10rpx; color: #8d95a8; font-size: 20rpx; }.missed-member-tag { margin-left: 10rpx; color: #596178; font-size: 18rpx; }
.team-status-placeholder { margin: 0 18rpx 18rpx; padding: 22rpx 18rpx; border-radius: 9rpx; color: #8d95a8; background: #141428; font-size: 23rpx; text-align: center; }
.status-footer { margin: 6rpx 0 20rpx; color: #66708a; font-size: 21rpx; text-align: center; }.bottom-space { height: 100rpx; }
.arrival-team-card { cursor: pointer; }.arrival-arrow { margin-left: auto; color: #66708a; font-size: 38rpx; line-height: 1; }.arrival-card-body { padding: 20rpx 12rpx 14rpx; display: flex; }.arrival-count { flex: 1; display: flex; flex-direction: column; align-items: center; color: #747c91; font-size: 20rpx; }.arrival-count-number { margin-bottom: 4rpx; color: #f0f0f5; font-size: 29rpx; font-weight: 600; }.arrival-card-footer { padding: 0 18rpx 16rpx; display: flex; justify-content: space-between; color: #66708a; font-size: 20rpx; }
.arrival-team-meta { padding: 12rpx 18rpx 0; color: #8d95a8; font-size: 20rpx; }.arrival-detail-meta { padding: 16rpx 0 0; }.arrival-meta-line { min-width: 0; display: flex; align-items: baseline; line-height: 1.55; }.arrival-meta-line + .arrival-meta-line { margin-top: 4rpx; }.arrival-meta-label { width: 62rpx; flex-shrink: 0; color: #66708a; }.arrival-meta-value { min-width: 0; flex: 1; color: #aab4c8; word-break: break-all; }.clan-tag-copy { min-width: 0; overflow: hidden; color: #74b9ff; text-decoration: underline; text-overflow: ellipsis; white-space: nowrap; }
.detail-back { height: 58rpx; margin-bottom: 16rpx; display: flex; align-items: center; color: #74b9ff; font-size: 24rpx; }.detail-back-icon { margin-right: 8rpx; font-size: 40rpx; line-height: 1; }.arrival-detail-title { min-width: 0; overflow: hidden; color: #f0f0f5; font-size: 28rpx; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }
.member-list-card { overflow: hidden; border: 1rpx solid #2a2a4a; border-radius: 14rpx; background: #18182d; }.member-list-header, .arrival-member-row { min-height: 64rpx; padding: 10rpx 16rpx; display: flex; align-items: center; box-sizing: border-box; }.member-list-header { color: #747c91; background: #202037; font-size: 21rpx; }.arrival-member-row { border-top: 1rpx solid #292943; color: #d8dce8; font-size: 23rpx; }.arrival-name-col { min-width: 0; flex: 1; }.arrival-name-wrap { display: flex; align-items: center; }.arrival-role-col { width: 112rpx; color: #8d95a8; text-align: center; }.arrival-th-col { width: 82rpx; color: #aab4c8; text-align: right; }.arrival-dot { width: 10rpx; height: 10rpx; margin-right: 10rpx; flex-shrink: 0; border-radius: 50%; background: #66708a; }.arrival-member-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }.arrival-status-label { margin-left: 10rpx; flex-shrink: 0; color: #fdcb6e; font-size: 18rpx; }.arrival-missing { color: #ff8a86; background: rgba(255,118,117,.06); }.arrival-missing .arrival-dot { background: #ff7675; }.arrival-extra { color: #65d6a7; background: rgba(0,184,148,.06); }.arrival-extra .arrival-dot { background: #00b894; }.arrival-substitute_present { color: #f5d783; background: rgba(253,203,110,.08); }.arrival-substitute_present .arrival-dot { background: #fdcb6e; }.arrival-substitute_missing { color: #a89b78; background: rgba(253,203,110,.04); }.arrival-substitute_missing .arrival-dot { border: 1rpx solid #c8a957; background: transparent; }.arrival-present .arrival-dot { background: #66708a; }.arrival-empty { padding: 70rpx 20rpx; color: #66708a; font-size: 24rpx; text-align: center; }
</style>
