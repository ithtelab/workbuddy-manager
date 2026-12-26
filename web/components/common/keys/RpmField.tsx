'use client';

import {useId, type ReactNode} from 'react';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {useT} from '@/lib/i18n/provider';
import {MAX_RPM, parseRpm} from '@/lib/rpm';
import {cn} from '@/lib/utils';

interface RpmFieldProps {
  label: string;
  hint: string;
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  inputClassName?: string;
  children?: ReactNode;
}

export function RpmField({label, hint, value, onChange, disabled, inputClassName, children}: RpmFieldProps) {
  const t = useT();
  const id = useId();
  const invalid = parseRpm(value) === null;
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id} className="text-xs leading-4">{label}</Label>
      <div className="flex items-center gap-2">
        <Input
          id={id}
          inputMode="numeric"
          className={cn('scroll-mb-20', inputClassName)}
          placeholder="0"
          value={value}
          onChange={(e) => onChange(e.currentTarget.value)}
          aria-invalid={invalid}
          aria-describedby={`${id}-hint`}
          disabled={disabled}
        />
        {children}
      </div>
      <p id={`${id}-hint`} className={invalid ? 'text-xs text-destructive' : 'text-xs leading-4 text-muted-foreground'} aria-live="polite">
        {invalid ? t('security.rpmInvalid', {max: MAX_RPM}) : hint}
      </p>
    </div>
  );
}
