#!/usr/bin/env python3
import argparse
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


SITE_TIME_ZONE = ZoneInfo('Asia/Shanghai')
ESTIMATED_WAR_DURATION = timedelta(hours=48)
SCHEDULE_POLL_LEAD = timedelta(hours=4)
FIRST_DELAY = timedelta(hours=1)
REGISTRATION_INTERVAL = timedelta(minutes=30)
TIME_FORMAT = '%Y-%m-%d %H:%M'


def next_interval(anchor, now):
    elapsed = (now - anchor) // REGISTRATION_INTERVAL
    return anchor + (elapsed + 1) * REGISTRATION_INTERVAL


def get_round_plan(round_time, now, complete=False):
    estimated_end = round_time + ESTIMATED_WAR_DURATION
    poll_home_from = estimated_end - SCHEDULE_POLL_LEAD
    first_registration = round_time + FIRST_DELAY
    minute_marks = sorted([first_registration.minute, (first_registration.minute + 30) % 60])
    current_slot = None
    next_slot = first_registration
    if now >= first_registration:
        elapsed_slots = (now - first_registration) // REGISTRATION_INTERVAL
        current_slot = first_registration + elapsed_slots * REGISTRATION_INTERVAL
        next_slot = current_slot + REGISTRATION_INTERVAL
    if complete:
        if now < poll_home_from:
            action, next_run = 'wait_for_discovery', poll_home_from
        else:
            action, next_run = 'discover', next_interval(poll_home_from, now)
    elif now <= round_time:
        next_run = next_interval(round_time, now) if now < round_time else first_registration
        action = 'verify_round_time'
    elif now < first_registration:
        action, next_run = 'wait_for_registration', first_registration
    else:
        action, next_run = 'register', next_slot
    return {
        'round_time': round_time.isoformat(timespec='minutes'),
        'estimated_end': estimated_end.isoformat(timespec='minutes'),
        'poll_home_from': poll_home_from.isoformat(timespec='minutes'),
        'poll_home_now': now < round_time or now >= poll_home_from,
        'first_registration': first_registration.isoformat(timespec='minutes'),
        'minute_marks': minute_marks,
        'current_slot': current_slot.isoformat(timespec='minutes') if current_slot else None,
        'next_slot': next_slot.isoformat(timespec='minutes'),
        'action': action,
        'next_run': next_run.isoformat(timespec='minutes'),
    }


def parse_site_time(value):
    try:
        return datetime.strptime(value, TIME_FORMAT).replace(tzinfo=SITE_TIME_ZONE)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f'时间必须使用 YYYY-MM-DD HH:MM 格式：{value}') from exc


def main():
    parser = argparse.ArgumentParser(description='根据 CFA 页面开战时间计算下一轮赛程监测窗口和本轮登记时点。')
    parser.add_argument('round_time', type=parse_site_time, help='页面 Round Time，北京时间')
    parser.add_argument('--now', type=parse_site_time, help='用于复盘的北京时间')
    parser.add_argument('--complete', action='store_true', help='当前轮次已收齐结果，安排下一轮赛程监测')
    args = parser.parse_args()
    now = args.now or datetime.now(SITE_TIME_ZONE)
    print(json.dumps(get_round_plan(args.round_time, now, args.complete)))


if __name__ == '__main__':
    main()
