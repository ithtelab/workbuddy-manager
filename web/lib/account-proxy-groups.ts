/** 只按已有线路的最近出口分组。没有检测记录时保留原来的顺序和选项。 */
export function groupAccountProxies(
  routes: readonly string[],
  regions?: Readonly<Record<string, string>>,
) {
  const grouped = new Map<string, string[]>();
  for (const name of routes) {
    const raw = regions && Object.prototype.hasOwnProperty.call(regions, name) ? regions[name] : '';
    const value = typeof raw === 'string' ? raw.trim() : '';
    const region = /^[a-zA-Z]{2}$/.test(value) ? value.toUpperCase() : value;
    const names = grouped.get(region);
    if (names) names.push(name);
    else grouped.set(region, [name]);
  }
  return Array.from(grouped, ([region, names]) => ({region, names})).sort(
    (a, b) => Number(!a.region) - Number(!b.region) || a.region.localeCompare(b.region),
  );
}
