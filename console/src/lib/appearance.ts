import { Appearance } from '@cerulean-works/ui';

/** Light, dark or the system's, kept in a cookie that app.html's script reads before the first paint. */
export const appearance = new Appearance({ cookie: 'nest-theme', path: '/console' });
