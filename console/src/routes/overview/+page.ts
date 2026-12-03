import { redirect } from '@sveltejs/kit';
import { resolve } from '$app/paths';

// The old Console's landing page (`#/overview`, linked from the listener's pages) is Home.
export const load = () => redirect(307, resolve('/'));
