import type {ProxyProbe} from './types';

/** 仅依据最近一次成功检测返回的国家或地区，失败或未记录时不推断。 */
export function proxyRegion(probe?: ProxyProbe | null): string {
  const value = probe?.ok ? probe.country?.trim() ?? '' : '';
  return /^[A-Za-z]{2}$/.test(value) ? value.toUpperCase() : value;
}

const namesByLocale = new Map<string, Intl.DisplayNames>();

export function regionLabel(region: string, locale: string): string {
  if (!/^[A-Z]{2}$/.test(region) || !Intl.DisplayNames) return region;
  let names = namesByLocale.get(locale);
  if (!names) {
    names = new Intl.DisplayNames(locale, {type: 'region', fallback: 'none'});
    namesByLocale.set(locale, names);
  }
  const name = names.of(region);
  return name && name !== region ? name + ' (' + region + ')' : region;
}
