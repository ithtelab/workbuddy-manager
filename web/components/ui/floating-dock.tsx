/**
 * Note: Use position fixed according to your needs
 * Desktop navbar is better positioned at the bottom
 * Mobile navbar is better positioned at bottom right.
 **/

import {cn} from '@/lib/utils';
import Link from 'next/link';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';
import {useT} from '@/lib/i18n/provider';
import {splitByGroup} from '@/lib/dock-groups';
import {IconLayoutNavbarCollapse} from '@tabler/icons-react';
import {
  AnimatePresence,
  MotionValue,
  motion,
  useMotionValue,
  useSpring,
  useTransform,
} from 'motion/react';

import {Fragment, useEffect, useRef, useState, memo, useCallback} from 'react';

export type FloatingDockItem = {
  title: string;
  icon: React.ReactNode;
  href?: string;
  onClick?: () => void;
  tooltip?: string;
  slot?: string;
  external?: boolean;
  /** 分组键：相邻两项不同时，两组之间画一条分隔线（见 `@/lib/dock-groups`）。 */
  groupKey?: string;
  /** 分组名（已翻译）。桌面端挂在分隔线上做 hover 提示，移动端直接显示。 */
  groupLabel?: string;
};

export const FloatingDock = ({
  items,
  desktopClassName,
  mobileClassName,
  mobileButtonClassName,
}: {
  items: FloatingDockItem[];
  desktopClassName?: string;
  mobileClassName?: string;
  mobileButtonClassName?: string;
}) => {
  return (
    <>
      <FloatingDockDesktop items={items} className={desktopClassName} />
      <FloatingDockMobile
        items={items}
        className={mobileClassName}
        buttonClassName={mobileButtonClassName}
      />
    </>
  );
};

const FloatingDockMobile = memo(({
  items,
  className,
  buttonClassName,
}: {
  items: FloatingDockItem[];
  className?: string;
  buttonClassName?: string;
}) => {
  const t = useT();
  const [open, setOpen] = useState(false);
  const groups = splitByGroup(items);
  const actionSelected = useRef(false);

  // 浮层通过 Portal 挂在 body 上。转到桌面布局时也要收起，不能只隐藏触发按钮。
  useEffect(() => {
    if (!open) return;
    const desktop = window.matchMedia('(min-width: 48rem)');
    const closeOnDesktop = () => {
      if (desktop.matches) setOpen(false);
    };
    desktop.addEventListener('change', closeOnDesktop);
    return () => desktop.removeEventListener('change', closeOnDesktop);
  }, [open]);

  const itemClass = 'flex min-h-10 w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-sm hover:bg-muted focus-visible:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring';

  return (
    <div className={cn('relative block md:hidden', className)}>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <button
            type="button"
            data-slot="dock-mobile-toggle"
            aria-label={t('dock.navigation')}
            className={cn(
              'flex h-8 w-8 items-center justify-center rounded-full bg-muted focus-visible:ring-2 focus-visible:ring-ring',
              buttonClassName,
            )}
          >
            <IconLayoutNavbarCollapse
              className={cn('h-4 w-4 text-muted-foreground motion-safe:transition-transform', open && 'rotate-180')}
            />
          </button>
        </PopoverTrigger>
        <PopoverContent
          data-slot="dock-mobile-menu"
          data-dock-no-drag="true"
          aria-label={t('dock.navigation')}
          side="top"
          align="end"
          sideOffset={8}
          collisionPadding={12}
          onCloseAutoFocus={(event) => {
            // 新弹窗已接管焦点时，不再拉回已隐藏的底栏。
            if (actionSelected.current) event.preventDefault();
            actionSelected.current = false;
          }}
          className="w-48 max-w-[calc(100vw-1.5rem)] max-h-[min(70dvh,var(--radix-popover-content-available-height))] overflow-y-auto overscroll-contain rounded-2xl p-1.5 shadow-lg"
        >
          {groups.map((group, groupIndex) => (
            <Fragment key={group.key || 'group-' + groupIndex}>
              {groupIndex > 0 && (
                <div
                  data-slot="dock-group-separator"
                  className="mx-2 my-1 border-t"
                >
                  {group.label ? (
                    <span className="block px-1 pt-1.5 text-xs text-muted-foreground">{group.label}</span>
                  ) : null}
                </div>
              )}
              {group.items.map((item) => item.href ? (
                <Link
                  key={item.title}
                  href={item.href}
                  prefetch={false}
                  aria-label={item.title}
                  onNavigate={() => setOpen(false)}
                  className={itemClass}
                  {...((item.external || item.href.startsWith('https://')) ?
                    {target: '_blank', rel: 'noopener noreferrer'} :
                    {})}
                >
                  {item.icon}
                  {item.title}
                </Link>
              ) : (
                <button
                  key={item.title}
                  type="button"
                  data-slot={item.slot}
                  className={itemClass}
                  onClick={() => {
                    actionSelected.current = true;
                    setOpen(false);
                    item.onClick?.();
                  }}
                >
                  {item.icon}
                  {item.title}
                </button>
              ))}
            </Fragment>
          ))}
        </PopoverContent>
      </Popover>
    </div>
  );
});

FloatingDockMobile.displayName = 'FloatingDockMobile';

/**
 * 分隔线的「命中区」半宽（px）。
 *
 * 为什么要留宽、而且**不能**靠分隔线自己的 hover 事件：
 *
 * 底栏是会放大的——鼠标一动，附近的图标就从 40px 长到 70px，整个底栏随之变宽
 * （实测 725 → 787px）。底栏是 `translateX(-50%)` 居中的，于是**分隔线会从光标
 * 底下挪走**（实测挪 8~30px，而线本身只有 1px 宽 + 8px 内边距）。用
 * `onMouseEnter`/`onMouseLeave` 的结果是「组名亮一下又灭」：用户在界面上看到的
 * 是一次闪烁，而代码里看不出任何异常。
 *
 * 所以判据改成在底栏的 mousemove 里**当场量**每条分隔线的矩形，看光标落在谁的
 * 命中区里。光标不动、只有布局在动时不会再触发 mousemove，标签就留在屏幕上——
 * 这正是想要的：它是「我把鼠标放上去了」的反馈，不该被图标放大挤掉。
 */
const DIVIDER_HIT_SLOP = 10;

const FloatingDockDesktop = memo(
    ({
      items,
      className,
    }: {
    items: FloatingDockItem[];
    className?: string;
  }) => {
      const t = useT();
      const mouseX = useMotionValue(Infinity);
      const rootRef = useRef<HTMLDivElement>(null);
      const [activeDivider, setActiveDivider] = useState<number | null>(null);

      const handleMouseMove = useCallback(
          (e: React.MouseEvent) => {
            mouseX.set(e.pageX);

            const nodes =
              rootRef.current?.querySelectorAll('[data-slot=dock-group-divider]');
            let next: number | null = null;
            if (nodes) {
              for (let i = 0; i < nodes.length; i += 1) {
                const rect = nodes[i].getBoundingClientRect();
                if (e.clientX >= rect.left - DIVIDER_HIT_SLOP &&
                    e.clientX <= rect.right + DIVIDER_HIT_SLOP) {
                  next = i;
                  break;
                }
              }
            }
            // 值没变时 React 会跳过重渲染，所以这里可以放心每次 mousemove 都设。
            setActiveDivider(next);
          },
          [mouseX],
      );

      const handleMouseLeave = useCallback(() => {
        mouseX.set(Infinity);
        setActiveDivider(null);
      }, [mouseX]);

      return (
        <motion.div
          ref={rootRef}
          role="navigation"
          aria-label={t('dock.navigation')}
          onMouseMove={handleMouseMove}
          onMouseLeave={handleMouseLeave}
          className={cn(
              'mx-auto hidden items-end gap-2 rounded-xl bg-gray-50 px-2 pb-2 md:flex dark:bg-neutral-900',
              className,
          )}
        >
          {(() => {
            // 按 groupKey 切组。原来的写法是「以 title === 'divider' 的哨兵条目为界
            // 切成两段」——只支持两段，而且注释里正解释着「不能写死 slice(0, 3)：
            // 写死会把多出来的那个图标静默丢掉（曾经把『密钥』挤掉过）」。
            // 改成按分组键切之后，段数由数据决定，不再有「第几段」这个概念。
            const groups = splitByGroup(items);

            return (
              <>
                {groups.map((group, index) => (
                  <Fragment key={group.key || `group-${index}`}>
                    {/* `activeDivider` 数的是**分隔线**在 DOM 里的序号，而这里只有
                        `index > 0` 的组才画线（第一组之前没有线），所以是 index - 1。 */}
                    {index > 0 &&
                      <GroupDivider label={group.label} active={activeDivider === index - 1} />}
                    <div className="flex items-end gap-2">
                      {group.items.map((item) => (
                        <IconContainer mouseX={mouseX} key={item.title} {...item} />
                      ))}
                    </div>
                  </Fragment>
                ))}
              </>
            );
          })()}
        </motion.div>
      );
    },
);

FloatingDockDesktop.displayName = 'FloatingDockDesktop';

/**
 * 组间分隔线。光标靠近时在线的上方显示组名——**这是这一批要修的那句「分隔线无标签」**：
 * 原来的竖线不带任何说明，用户只能猜它分开的是什么。
 *
 * 为什么组名走「靠近才显示」而不是常显：底栏的高度是写死的 `h-16`，图标 hover 时会从
 * 40px 放大到 70px（本来就溢出容器）。再加一行常显的组名会把底栏顶高、并和放大后的
 * 图标打架。
 *
 * ⚠️ `active` 由**父组件按光标位置算**，本组件刻意不带自己的 hover 状态——理由见
 * `DIVIDER_HIT_SLOP` 上面那段（元素会被图标放大推走）。
 */
const GroupDivider = memo(({label, active}: {label?: string; active: boolean}) => {
  return (
    <div
      data-slot="dock-group-divider"
      className="relative flex items-center justify-center px-1 mx-1 self-stretch mt-3"
    >
      <div className="w-px h-full bg-border"></div>
      <AnimatePresence>
        {active && label ? (
          <motion.div
            initial={{opacity: 0, y: 10, x: '-50%'}}
            animate={{opacity: 1, y: 0, x: '-50%'}}
            exit={{opacity: 0, y: 2, x: '-50%'}}
            className="absolute -top-8 left-1/2 w-fit whitespace-nowrap rounded-md border border-gray-200 bg-gray-100 px-2 py-0.5 text-xs text-neutral-700 dark:border-neutral-900 dark:bg-neutral-800 dark:text-white"
          >
            {label}
          </motion.div>
        ) : null}
      </AnimatePresence>
    </div>
  );
});

GroupDivider.displayName = 'GroupDivider';

const IconContainer = memo(
    ({
      mouseX,
      title,
      icon,
      href,
      onClick,
      tooltip,
      slot,
      external,
    }: FloatingDockItem & {mouseX: MotionValue}) => {
      const ref = useRef<HTMLDivElement>(null);

      const distance = useTransform(mouseX, (val) => {
        const bounds = ref.current?.getBoundingClientRect() ?? {x: 0, width: 0};

        return val - bounds.x - bounds.width / 2;
      });

      const widthTransform = useTransform(distance, [-150, 0, 150], [40, 70, 40]);
      const heightTransform = useTransform(
          distance,
          [-150, 0, 150],
          [40, 70, 40],
      );

      const widthTransformIcon = useTransform(
          distance,
          [-150, 0, 150],
          [20, 35, 20],
      );
      const heightTransformIcon = useTransform(
          distance,
          [-150, 0, 150],
          [20, 35, 20],
      );

      const width = useSpring(widthTransform, {
        mass: 0.1,
        stiffness: 150,
        damping: 12,
      });
      const height = useSpring(heightTransform, {
        mass: 0.1,
        stiffness: 150,
        damping: 12,
      });

      const widthIcon = useSpring(widthTransformIcon, {
        mass: 0.1,
        stiffness: 150,
        damping: 12,
      });
      const heightIcon = useSpring(heightTransformIcon, {
        mass: 0.1,
        stiffness: 150,
        damping: 12,
      });

      const [hovered, setHovered] = useState(false);
      const [focused, setFocused] = useState(false);
      const interaction = {
        className: 'rounded-full focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2',
        onFocus: (event: React.FocusEvent<HTMLElement>) => setFocused(event.currentTarget.matches(':focus-visible')),
        onBlur: () => setFocused(false),
      };

      const handleMouseEnter = useCallback(() => {
        setHovered(true);
      }, []);

      const handleMouseLeave = useCallback(() => {
        setHovered(false);
      }, []);

      const content = (
        <motion.div
          ref={ref}
          style={{width, height}}
          onMouseEnter={handleMouseEnter}
          onMouseLeave={handleMouseLeave}
          className="relative flex aspect-square items-center justify-center rounded-full bg-gray-200 cursor-pointer dark:bg-neutral-800"
        >
          <AnimatePresence>
            {(hovered || focused) && (
              <motion.div
                initial={{opacity: 0, y: 10, x: '-50%'}}
                animate={{opacity: 1, y: 0, x: '-50%'}}
                exit={{opacity: 0, y: 2, x: '-50%'}}
                className="absolute -top-8 left-1/2 w-fit rounded-md border border-gray-200 bg-gray-100 px-2 py-0.5 text-xs whitespace-pre text-neutral-700 dark:border-neutral-900 dark:bg-neutral-800 dark:text-white"
              >
                {tooltip || title}
              </motion.div>
            )}
          </AnimatePresence>
          <motion.div
            style={{width: widthIcon, height: heightIcon}}
            className="flex items-center justify-center"
          >
            {icon}
          </motion.div>
        </motion.div>
      );

      if (!href) return (
        <button type="button" data-slot={slot} onClick={onClick} aria-label={title} {...interaction}>
          {content}
        </button>
      );
      // 站内切页要保留内存中的进行中任务，Link 会自动补上部署前缀。
      return (
        <Link
          href={href}
          prefetch={false}
          aria-label={title}
          {...interaction}
          {...((external || href.startsWith('https://')) ?
            {target: '_blank', rel: 'noopener noreferrer'} :
            {})}
        >
          {content}
        </Link>
      );
    },
);

IconContainer.displayName = 'IconContainer';
