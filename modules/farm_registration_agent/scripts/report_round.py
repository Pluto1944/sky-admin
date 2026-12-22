#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

from configuration import read_profile

MATCH_TYPES = {'Internal': '内部', 'Alliance': '同盟', 'External': '外部'}
OUTCOMES = {'Win': '赢', 'Lose': '输'}


def format_clan(name, tag):
    escaped = ' '.join(name.splitlines()).replace('\\', '\\\\').replace('|', '\\|')
    return f'{escaped} `{tag}`'


def result_row(clan, opponent, kind, side):
    outcome = '失败' if kind == 'External' else OUTCOMES[side]
    return f'| {clan} | {opponent} | {MATCH_TYPES[kind]} | {outcome} |'


def render_report(results, camp_order, bzlm=None, bzlm_tag=None):
    lines = ['| 部落 | 对手 | 匹配情况 | 结果 |', '| --- | --- | --- | --- |']
    for tag in camp_order:
        if tag not in results:
            continue
        entry = results[tag]
        kind = entry['type']
        if kind not in MATCH_TYPES:
            continue
        clan = format_clan(entry['clan'], tag)
        opponent = format_clan(entry['opponent'], entry['opponent_tag'])
        lines.append(result_row(clan, opponent, kind, entry['cfa_side']))
    if bzlm:
        ours, opponent = sorted(bzlm['clans'], key=lambda clan: clan['tag'] != bzlm_tag)
        if ours['tag'] != bzlm_tag or opponent['tag'] == bzlm_tag:
            raise ValueError('invalid BZLM clan pair')
        kind = bzlm['source_type']
        winner = bzlm.get('winner_tag')
        if kind != 'External' and winner not in (ours['tag'], opponent['tag']):
            raise ValueError('BZLM match result has no verified winner')
        lines.append(result_row(
            format_clan(ours['name'], ours['tag']),
            format_clan(opponent['name'], opponent['tag']),
            kind, 'Win' if winner == bzlm_tag else 'Lose',
        ))
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description='按互刷营序生成 CFA 和已核实的不战登记结果表。')
    parser.add_argument('round_state', type=Path, help='CFA 每轮登记状态 JSON')
    parser.add_argument('--profile', type=Path, required=True, help='private workflow profile')
    args = parser.parse_args()
    path = args.round_state
    profile = read_profile(args.profile)
    state = json.loads(path.read_text(encoding='utf-8'))
    bzlm_path = profile['state_dir'] / 'bzlm' / f"{state['round']}.json"
    bzlm = json.loads(bzlm_path.read_text(encoding='utf-8')) if bzlm_path.is_file() else None
    if bzlm and (bzlm['source'] != 'BZLM' or bzlm['round_key'] != state['round']):
        raise ValueError('BZLM result belongs to a different round')
    print(render_report(state['results'], profile['camp_order'], bzlm, profile.get('bzlm_tag')))


if __name__ == '__main__':
    main()
