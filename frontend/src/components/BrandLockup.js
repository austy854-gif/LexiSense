import { useTheme } from '../contexts/ThemeContext';

/**
 * LexiSense lockup (bookmark mark + wordmark) for the app sidebar, the auth
 * cards and the landing header.
 * The app follows the app theme, so the light lockup (ink wordmark) is used on
 * light surfaces and the dark lockup (light wordmark) on dark surfaces; the
 * brand guide forbids the light version on dark backgrounds.
 */
export function BrandLockup({ className = 'h-10 w-auto' }) {
  const { theme } = useTheme();
  const variant = theme === 'dark' ? 'dark' : 'light';
  return (
    <img
      src={`${process.env.PUBLIC_URL || ''}/brand/lexisense-lockup-${variant}.svg`}
      alt="LexiSense"
      width="157"
      height="40"
      className={className}
    />
  );
}
