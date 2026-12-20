import { describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import ComputeNetworkNotice from './ComputeNetworkNotice.svelte';
import { COMPUTE_NETWORK_DOCS } from '#lib/messages.ts';

describe('ComputeNetworkNotice', () => {
	it('says a none Platform has no internet access and links the guide', async () => {
		const view = render(ComputeNetworkNotice, { computeNetwork: 'none' });
		await expect
			.element(view.getByTestId('compute-network-notice'))
			.toHaveTextContent('Compute nodes on this Platform have no internet access.');
		const link = view.container.querySelector('a');
		expect(link?.getAttribute('href')).toBe(COMPUTE_NETWORK_DOCS);
		expect(view.container.textContent).toContain('HF_HUB_OFFLINE=1');
	});

	it('shows nothing for a full Platform or a server that says nothing', async () => {
		for (const computeNetwork of ['full', null, undefined]) {
			const view = render(ComputeNetworkNotice, { computeNetwork });
			expect(view.container.textContent?.trim()).toBe('');
			view.unmount();
		}
	});
});
