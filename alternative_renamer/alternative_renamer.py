import os
import sys
import re
import unicodedata
from opencc import OpenCC

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from common.config import Config
from common.logger import setup_logger
from common.emby_client import EmbyClient
from common.tmdb_client import fetch_tmdb_detail

cc = OpenCC('t2s')
log = setup_logger('alt_renamer')

config = {
    'EMBY_SERVER': 'http://xxx:8096',
    'API_KEY': '',
    'USER_ID': '',
    'TMDB_KEY': '',
    'LIB_NAME': '',
    'DRY_RUN': True,
    'ADD_HANT_TITLE': True,
}

arr_invalid_char = ['ā', 'á', 'ǎ', 'à', 'ē', 'é', 'ě', 'è', 'ī', 'í', 'ǐ', 'ì',
                    'ō', 'ó', 'ǒ', 'ò', 'ū', 'ú', 'ǔ', 'ù', 'ǖ', 'ǘ', 'ǚ', 'ǜ',
                    'デ', 'ô', 'â', 'Ś', 'ü', 'É']

# 阿拉伯文/维吾尔文/泰文/希伯来文等小语种特殊字符过滤正则
NON_TARGET_LANG_REGEX = re.compile(r'[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF\u0E00-\u0E7F\u0590-\u05FF]')

def invalid_char_in_str(name: str) -> bool:
    if not name:
        return True
    if any(invalid_char in name for invalid_char in arr_invalid_char):
        return True
    if NON_TARGET_LANG_REGEX.search(name):
        return True
    return False


def normalize_alias(name: str) -> str:
    """
    将别名规范化为去重指纹，抵消 Emby 生成 SortName 时的改写行为：
    - 全角/半角统一 (NFKC)
    - 转小写
    - 去除数字前导零 (如 0000000002 -> 2)
    - 忽略标点符号、特殊符号（如 ～ ~ - : , . & ' 等）和空白字符
    """
    if not name:
        return ''
    s = unicodedata.normalize('NFKC', name).lower()
    s = re.sub(r'(?<!\d)0+(\d+)', r'\1', s)
    fingerprint = ''.join(ch for ch in s if unicodedata.category(ch)[0] in ('L', 'N'))
    return fingerprint if fingerprint else s.strip()


def merge_alternative_names(old_sort_name: str, item_name: str, raw_alt_names: list, name_spliter: str = ' / '):
    """
    基于规范化指纹合并并去重别名，防止因特殊字符/Emby SortName 规范化导致的无限重复追加。
    同时自动清洗已有 SortName 中的重复片段。
    返回: (sort_name_all, changed)
    """
    raw_old_names = [
        re.sub(r'\s+', ' ', n).strip()
        for n in re.split(r'\s+/\s+|／', old_sort_name)
        if n and n.strip()
    ] if old_sort_name else []

    if not raw_old_names and item_name:
        raw_old_names = [re.sub(r'\s+', ' ', item_name).strip()]

    existing_norm_set = set()
    res = []
    deduped = False

    for old_n in raw_old_names:
        norm_old = normalize_alias(old_n)
        if norm_old and norm_old not in existing_norm_set:
            res.append(old_n)
            existing_norm_set.add(norm_old)
        elif norm_old:
            deduped = True

    # 预清洗：若别名字符串内部带有 '/' 或 '／'，先打散为单别名独立比对
    clean_alt_list = []
    for raw_alt in raw_alt_names:
        if raw_alt:
            parts = [
                re.sub(r'\s+', ' ', p).strip()
                for p in re.split(r'[/／]', raw_alt)
                if p and p.strip()
            ]
            clean_alt_list.extend(parts)

    new_added = False
    for clean_name in clean_alt_list:
        if not clean_name or invalid_char_in_str(clean_name):
            continue
        norm_clean = normalize_alias(clean_name)
        if norm_clean and norm_clean not in existing_norm_set:
            res.append(clean_name)
            existing_norm_set.add(norm_clean)
            new_added = True

    sort_name_all = name_spliter.join(res)
    changed = (new_added or deduped) and sort_name_all != old_sort_name
    return sort_name_all, changed

def run_renamer(sys_config: Config = None):
    cfg = sys_config or Config()
    cfg.load_script_config(config)

    client = EmbyClient(cfg)
    process_count = 0

    if not cfg.LIB_NAME:
        log.error("❌ LIB_NAME 未配置，无法处理。")
        return

    libs = cfg.LIB_NAME.split(',')
    for lib_name in libs:
        lib_name = lib_name.strip()
        parent_id = client.get_library_id(lib_name)
        if not parent_id:
            continue

        items = client.get_lib_items(parent_id)
        log.info(f'📁 ════════ [别名刮削: {lib_name}] 共有 {len(items)} 个条目，开始处理 ════════')

        for item in items:
            item_id = item['Id']
            item_name = item['Name']
            is_movie = item.get('Type') == 'Movie'

            if 'ProviderIds' in item and 'Tmdb' in item['ProviderIds']:
                tmdb_id = item['ProviderIds']['Tmdb']
                tmdb_data, is_cache = fetch_tmdb_detail(client.session, cfg.TMDB_KEY, tmdb_id, is_movie=is_movie)
                from_cache = ' ⚡(Cache)' if is_cache else ''

                if not tmdb_data:
                    continue

                titles = tmdb_data.get("alternative_titles", {})
                raw_alt_names = titles.get("titles" if is_movie else "results", []) or []
                tmdb_alt_name = [x['title'] for x in raw_alt_names if x.get("iso_3166_1") == "CN"]

                if cfg.ADD_HANT_TITLE and tmdb_data.get('hant_trans'):
                    tmdb_alt_name.extend(tmdb_data['hant_trans'])

                if not tmdb_alt_name:
                    if not cfg.IS_DOCKER:
                        log.info(f'⏭️  [别名跳过] 《{item_name}》{from_cache} - 无可增别名')
                    continue

                emby_item = client.get_item(item_id)
                if not emby_item:
                    continue

                series_name = emby_item.get('Name', item_name)
                old_sort_name = emby_item.get('ForcedSortName') or emby_item.get('SortName', '')

                sort_name_all, changed = merge_alternative_names(old_sort_name, series_name, tmdb_alt_name)
                if not changed:
                    if not cfg.IS_DOCKER:
                        log.info(f'⏭️  [别名跳过] 《{series_name}》{from_cache} - 别名未变化')
                    continue
                else:
                    log.info(f'🏷️  [别名更新] 《{series_name}》{from_cache} ➔ 新增别名后: [{sort_name_all}]')

                emby_item['SortName'] = sort_name_all
                emby_item['ForcedSortName'] = sort_name_all
                if 'LockedFields' not in emby_item:
                    emby_item['LockedFields'] = []
                if 'SortName' not in emby_item['LockedFields']:
                    emby_item['LockedFields'].append('SortName')

                if client.update_item(item_id, emby_item):
                    process_count += 1
            else:
                log.info(f'⚠️  [别名跳过] 《{item_name}》未匹配到 TMDB ID，自动跳过')

    log.info(f'✅ [别名刮削完成] 成功更新 {process_count} 条条目')

run_renameer = run_renamer

if __name__ == '__main__':
    run_renamer()
