import { redirect } from '@sveltejs/kit';
import { resolve } from '$app/paths';

// The old Console's address for the Projects list (`#/admin/projects`), kept for bookmarks.
export const load = () => redirect(307, resolve('/admin'));
