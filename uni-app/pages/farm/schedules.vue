<template>
  <view class="page">
    <TopBar title="互刷开战时间" :show-back="true" back-fallback="/pages/settings/settings" />
    <scroll-view scroll-y class="content">
      <view v-if="loading" class="state">正在加载开战时间...</view>
      <view v-else-if="error" class="state state-error">
        <text>{{ error }}</text>
        <text class="retry" @tap="loadSchedules">点击重试</text>
      </view>
      <template v-else>
        <view class="account-strip">
          <view class="account-copy">
            <text class="account-label">自建互刷系统 · {{ roleLabel(me.role) }}</text>
            <text class="account-name">{{ me.display_name }} · {{ me.username }}</text>
          </view>
          <text class="logout" @tap="logout">退出登录</text>
        </view>

        <view v-if="nextSchedule" class="next-card">
          <text class="next-eyebrow">下一场开战时间 · 北京时间</text>
          <text class="next-date">{{ sourceLabel(nextSchedule.source) }} · {{ roundDate(nextSchedule.round_key) }}</text>
          <text class="next-time">{{ formatTime(nextSchedule.round_time) }}</text>
          <text class="next-round">来源轮次：{{ nextSchedule.source_round || '-' }}</text>
        </view>
        <view v-else class="empty-next">
          <text class="empty-title">暂未登记下一场开战时间</text>
          <text class="empty-desc">已到时间的轮次会保留在历史场次中。</text>
        </view>

        <view v-if="roundOptions.length" class="toolbar">
          <text class="section-title">各轮开战安排</text>
          <picker :range="roundOptions" range-key="label" :value="roundIndex" @change="onRoundChange">
            <view class="round-selector">
              <text>{{ selectedRoundLabel }}</text><text class="selector-arrow">⌄</text>
            </view>
          </picker>
        </view>
        <view v-else class="empty-card">暂无已登记场次</view>

        <view v-if="selectedRound" class="notice">精确时间仅对登录的互刷系统管理员账号开放；未登记的时间不会借用另一联盟的数据。</view>
        <view v-for="group in scheduleGroups" :key="group.source" class="source-card">
          <view class="source-head">
            <text class="source-name">{{ group.label }}</text>
            <text class="source-round-count">{{ group.schedules.length }} 条</text>
          </view>
          <view v-if="!group.schedules.length" class="source-empty">本轮暂无该联盟的开战时间登记</view>
          <view v-for="schedule in group.schedules" :key="schedule.source_round" class="schedule-row">
            <view class="schedule-main">
              <text class="schedule-time">{{ formatTime(schedule.round_time) || '暂未记录开战时间' }}</text>
              <text class="schedule-round">来源轮次：{{ schedule.source_round || '-' }}</text>
            </view>
            <text class="time-badge" :class="{ 'time-missing': !schedule.round_time }">
              {{ schedule.round_time ? '已记录' : '待补充' }}
            </text>
          </view>
        </view>
        <view v-if="roundOptions.length" class="bottom-space"></view>
      </template>
    </scroll-view>
  </view>
</template>

<script>
import TopBar from '@/components/TopBar.vue'
import { farmLogout, getFarmExternalSchedules, getFarmMe } from '@/utils/api.js'

export default {
  components: { TopBar },
  data() {
    return {
      loading: true,
      error: '',
      me: {},
      rounds: [],
      nextSchedule: null,
      currentRoundKey: '',
      selectedRoundKey: '',
      selectionTouched: false
    }
  },
  computed: {
    roundOptions() {
      return this.rounds.map(round => ({
        ...round,
        label: `${round.round_key === this.nextRoundKey ? '下一场' : '历史轮次'} · ${this.roundDate(round.round_key)}`
      }))
    },
    nextRoundKey() {
      return this.nextSchedule ? this.nextSchedule.round_key : ''
    },
    roundIndex() {
      return Math.max(0, this.roundOptions.findIndex(round => round.round_key === this.selectedRoundKey))
    },
    selectedRound() {
      return this.roundOptions[this.roundIndex] || null
    },
    selectedRoundLabel() {
      return this.selectedRound ? this.selectedRound.label : '选择场次'
    },
    scheduleGroups() {
      const sources = this.selectedRound && this.selectedRound.sources ? this.selectedRound.sources : {}
      return [
        { source: 'CFA', label: 'CFA 互刷联盟', schedules: sources.CFA || [] },
        { source: 'BZLM', label: '不战互刷联盟', schedules: sources.BZLM || [] }
      ]
    }
  },
  onShow() { this.loadSchedules() },
  onPullDownRefresh() {
    this.loadSchedules().finally(() => uni.stopPullDownRefresh())
  },
  methods: {
    async loadSchedules() {
      this.loading = true
      this.error = ''
      try {
        const account = await getFarmMe()
        if (!['creator', 'admin'].includes(account.role)) {
          this.me = account
          this.error = '仅自建互刷系统管理员账号可查看开战时间'
          return
        }
        const response = await getFarmExternalSchedules()
        this.me = account
        this.rounds = response.rounds || []
        this.nextSchedule = response.next_schedule || null
        this.currentRoundKey = response.current_round_key || ''
        const preferred = response.next_round_key || this.currentRoundKey
        this.selectedRoundKey = this.selectionTouched && this.rounds.some(item => item.round_key === this.selectedRoundKey)
          ? this.selectedRoundKey
          : preferred
      } catch (err) {
        this.error = err.message || '开战时间加载失败'
      } finally {
        this.loading = false
      }
    },
    onRoundChange(event) {
      const selected = this.roundOptions[Number(event.detail.value)]
      if (selected) {
        this.selectedRoundKey = selected.round_key
        this.selectionTouched = true
      }
    },
    sourceLabel(source) {
      return source === 'BZLM' ? '不战' : 'CFA'
    },
    roleLabel(role) {
      return role === 'creator' ? '超级管理员' : '管理员'
    },
    roundDate(roundKey) {
      const value = String(roundKey || '').replace(/^GLOBAL/, '')
      return /^\d{8}$/.test(value)
        ? `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}`
        : (roundKey || '未知轮次')
    },
    formatTime(value) {
      if (!value) return ''
      const timestamp = Date.parse(String(value).replace(' ', 'T'))
      if (Number.isNaN(timestamp)) return value
      const beijing = new Date(timestamp + 8 * 60 * 60 * 1000)
      const pad = number => String(number).padStart(2, '0')
      return `${beijing.getUTCFullYear()}-${pad(beijing.getUTCMonth() + 1)}-${pad(beijing.getUTCDate())} ${pad(beijing.getUTCHours())}:${pad(beijing.getUTCMinutes())}`
    },
    async logout() {
      try { await farmLogout() } catch (err) {}
      uni.removeStorageSync('farm_token')
      uni.removeStorageSync('farm_account')
      uni.switchTab({ url: '/pages/settings/settings' })
    }
  }
}
</script>

<style>
.page { height: 100vh; display: flex; flex-direction: column; color: #dce1ed; background: #0f0f23; }
.content { flex: 1; min-height: 0; padding: 24rpx; box-sizing: border-box; }
.state { display: flex; min-height: 320rpx; flex-direction: column; align-items: center; justify-content: center; color: #79849a; font-size: 25rpx; text-align: center; }
.state-error { color: #d98b86; }.retry { margin-top: 20rpx; padding: 10rpx 24rpx; color: #7db8ee; }
.account-strip { display: flex; align-items: center; justify-content: space-between; gap: 16rpx; padding: 18rpx 20rpx; margin-bottom: 18rpx; border: 1rpx solid #292945; border-radius: 14rpx; background: #18182d; }.account-copy { display: flex; min-width: 0; flex: 1; flex-direction: column; gap: 6rpx; }.account-label { color: #8290a9; font-size: 20rpx; }.account-name { overflow: hidden; color: #d7dce7; font-size: 22rpx; text-overflow: ellipsis; white-space: nowrap; }.logout { flex-shrink: 0; padding: 10rpx 8rpx; color: #dc8e89; font-size: 21rpx; }
.next-card { display: flex; flex-direction: column; padding: 30rpx 26rpx; margin-bottom: 24rpx; border: 1rpx solid rgba(220, 173, 101, .42); border-radius: 18rpx; background: linear-gradient(145deg, #302a2b, #1d1b2d); }.next-eyebrow { color: #e9bd73; font-size: 22rpx; }.next-date { margin-top: 18rpx; color: #dce1ed; font-size: 25rpx; }.next-time { margin-top: 8rpx; color: #fff3d4; font-size: 42rpx; font-weight: 700; letter-spacing: 1rpx; }.next-round { margin-top: 14rpx; color: #8490a6; font-size: 21rpx; }
.empty-next, .empty-card { padding: 30rpx 22rpx; margin-bottom: 22rpx; border: 1rpx solid #292945; border-radius: 14rpx; background: #18182d; text-align: center; }.empty-title { display: block; color: #d7dce7; font-size: 25rpx; }.empty-desc { display: block; margin-top: 10rpx; color: #79849a; font-size: 21rpx; line-height: 1.5; }.empty-card { color: #748198; font-size: 23rpx; }
.toolbar { display: flex; align-items: center; justify-content: space-between; gap: 16rpx; margin: 0 0 14rpx; }.section-title { flex-shrink: 0; color: #dce1ed; font-size: 24rpx; font-weight: 600; }.round-selector { display: flex; min-width: 290rpx; align-items: center; justify-content: space-between; gap: 12rpx; min-height: 68rpx; padding: 0 18rpx; border: 1rpx solid #30304d; border-radius: 12rpx; color: #d7dce7; background: #19192f; font-size: 21rpx; }.selector-arrow { color: #80bdf0; font-size: 28rpx; }
.notice { margin: 0 2rpx 18rpx; color: #76839b; font-size: 21rpx; line-height: 1.55; }.source-card { margin-bottom: 18rpx; overflow: hidden; border: 1rpx solid #292945; border-radius: 14rpx; background: #18182d; }.source-head { display: flex; align-items: center; justify-content: space-between; min-height: 78rpx; padding: 0 22rpx; border-bottom: 1rpx solid #292945; }.source-name { color: #e2e8f2; font-size: 27rpx; font-weight: 650; }.source-round-count { color: #748198; font-size: 21rpx; }.source-empty { padding: 34rpx 20rpx; color: #748198; font-size: 23rpx; line-height: 1.5; text-align: center; }
.schedule-row { display: flex; align-items: center; justify-content: space-between; gap: 16rpx; min-height: 104rpx; padding: 16rpx 22rpx; border-bottom: 1rpx solid #25253e; box-sizing: border-box; }.schedule-row:last-child { border-bottom: 0; }.schedule-main { display: flex; min-width: 0; flex: 1; flex-direction: column; gap: 8rpx; }.schedule-time { color: #f0c77d; font-size: 29rpx; font-weight: 650; }.schedule-round { color: #727d92; font-size: 20rpx; overflow-wrap: anywhere; }.time-badge { flex-shrink: 0; padding: 7rpx 12rpx; border-radius: 16rpx; color: #70ca99; background: rgba(66, 201, 139, .11); font-size: 19rpx; }.time-missing { color: #dcad65; background: rgba(220, 173, 101, .12); }.bottom-space { height: 36rpx; }
</style>
