import { redirect } from '@sveltejs/kit';
import { resolve } from '$app/paths';

// Project creation lives under Projects now (#144); the old address still gets there.
export const load = () => redirect(307, resolve('/projects/new'));
