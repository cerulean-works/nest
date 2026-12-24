import { describe, expect, it } from 'vitest';
import {
	eventRefWarning,
	ghCommand,
	inactiveText,
	missingText,
	needsPlatform,
	NUMERIC_ID,
	REF,
	REPOSITORY,
	statusOf,
	WORKFLOW
} from './ci.ts';

const TEMPLATE = "gh api repos/{repository} --jq '.id, .owner.id'";

describe('ghCommand', () => {
	it('names the repository typed', () => {
		expect(ghCommand(TEMPLATE, 'example-org/pipeline')).toBe(
			"gh api repos/example-org/pipeline --jq '.id, .owner.id'"
		);
	});

	it('keeps the placeholder until the name is owner/name', () => {
		expect(ghCommand(TEMPLATE, '')).toBe("gh api repos/OWNER/NAME --jq '.id, .owner.id'");
		expect(ghCommand(TEMPLATE, 'a b/c; rm -rf')).toBe(
			"gh api repos/OWNER/NAME --jq '.id, .owner.id'"
		);
	});
});

describe('the server’s patterns', () => {
	it('match what nest-db service-principal accepts', () => {
		expect(REPOSITORY.test('example-org/pipeline')).toBe(true);
		expect(REPOSITORY.test('example-org')).toBe(false);
		expect(NUMERIC_ID.test('123456789')).toBe(true);
		expect(NUMERIC_ID.test('12a')).toBe(false);
		expect(REF.test('refs/heads/main')).toBe(true);
		expect(REF.test('refs/tags/v1.0')).toBe(true);
		expect(REF.test('refs/heads/*')).toBe(false);
		expect(REF.test('main')).toBe(false);
		expect(WORKFLOW.test('.github/workflows/nest.yml')).toBe(true);
		expect(WORKFLOW.test('.github/workflows/sub/nest.yml')).toBe(false);
	});
});

describe('needsPlatform', () => {
	it('is true for run capabilities only', () => {
		expect(needsPlatform(['project.read'])).toBe(false);
		expect(needsPlatform(['project.read', 'run.read'])).toBe(true);
	});
});

describe('eventRefWarning', () => {
	it('warns when the event can never run on that kind of ref', () => {
		expect(eventRefWarning(['schedule'], 'refs/tags/v1')).toContain('default branch');
		expect(eventRefWarning(['release'], 'refs/heads/main')).toContain('tag');
	});

	it('is quiet when they fit', () => {
		expect(eventRefWarning(['push', 'schedule'], 'refs/heads/main')).toBeNull();
		expect(eventRefWarning(['release'], 'refs/tags/v1')).toBeNull();
	});
});

describe('statusOf', () => {
	it('says an approved request is active only while its principal is', () => {
		expect(statusOf({ status: 'approved', effective: true }).text).toBe('Active');
		expect(statusOf({ status: 'approved', effective: false }).tone).toBe('preempting');
		expect(statusOf({ status: 'pending', effective: false }).text).toBe('Waiting for approval');
	});
});

describe('reasons the server may add later', () => {
	it('names an unknown one as the server does, instead of failing the page', () => {
		expect(inactiveText('grant_revoked')).not.toBe('grant_revoked');
		expect(inactiveText('quota_revoked')).toBe('quota_revoked');
		expect(missingText(['future_setting' as never])).toBe('future_setting');
	});
});
