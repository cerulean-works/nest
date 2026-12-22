import { RecentVisits } from '@cerulean-works/ui';

/**
 * Pages opened lately (a project, its setup page, a user), newest first, kept in this browser per
 * signed-in user: the command menu lists them first. Only a page's address and name are kept.
 */
export const recent = new RecentVisits({ key: 'nest.console.recent', max: 6 });
