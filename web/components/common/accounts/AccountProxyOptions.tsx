'use client';

import {SelectGroup, SelectItem, SelectLabel} from '@/components/ui/select';
import {type groupAccountProxies} from '@/lib/account-proxy-groups';
import {useI18n} from '@/lib/i18n/provider';
import {regionLabel} from '@/lib/proxy-regions';

function routeOption(name: string) {
  return (
    <SelectItem key={name} value={`route:${name}`} textValue={name}>
      <span className="max-w-[min(15rem,65vw)] break-all">{name}</span>
    </SelectItem>
  );
}

/** 分组标题只提供最近检测的参考信息。提交时仍由管理员明确选择线路名。 */
export function AccountProxyOptions({groups}: {groups: ReturnType<typeof groupAccountProxies>}) {
  const {locale, t} = useI18n();
  if (groups.length === 1 && !groups[0].region) return groups[0].names.map(routeOption);
  return groups.map(({region, names}) => (
    <SelectGroup key={region}>
      <SelectLabel className="max-w-[min(17rem,75vw)] break-words border-t border-border/50 pt-2">
        {region ? `${t('settings.proxyLastTested')} · ${regionLabel(region, locale)}` : t('settings.proxyRegionUnknown')}
      </SelectLabel>
      {names.map(routeOption)}
    </SelectGroup>
  ));
}
