import '@testing-library/jest-dom';
import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SvTopBar } from '../SvTopBar';
import { buildNavItems } from '../../../navigation';

interface RenderTopBarOptions {
    onSettingsClick?: () => void;
    onImportClick?: () => void;
    onManualClick?: () => void;
    onVersionClick?: () => void;
}

function renderTopBar(navItems = buildNavItems({}), options: RenderTopBarOptions = {}) {
    const {
        onSettingsClick = () => {},
        onImportClick = () => {},
        onManualClick = () => {},
        onVersionClick,
    } = options;
    return render(
        <MemoryRouter>
            <SvTopBar
                isConnected
                version="0.0.0-test"
                navItems={navItems}
                onSettingsClick={onSettingsClick}
                onImportClick={onImportClick}
                onManualClick={onManualClick}
                onVersionClick={onVersionClick}
            />
        </MemoryRouter>,
    );
}

afterEach(() => {
    vi.restoreAllMocks();
});

describe('SvTopBar nav', () => {
    it('renders without duplicate-key warnings when REVIEW has no destination', () => {
        const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
        renderTopBar();
        const dupKeyCalls = consoleError.mock.calls.filter((args) =>
            String(args[0]).includes('same key'),
        );
        expect(dupKeyCalls).toHaveLength(0);
    });

    it('renders REVIEW as a disabled link exposing the reason to assistive tech', () => {
        renderTopBar();
        // The canonical disabled-link pattern: role="link" + aria-disabled (a bare
        // span's aria-disabled is ignored by most AT) and the reason in the
        // accessible name (the title tooltip is mouse-only).
        const tab = screen.getByRole('link', { name: /review — no jobs awaiting review/i });
        expect(tab).toHaveAttribute('aria-disabled', 'true');
        expect(tab).not.toHaveAttribute('href');
    });

    it('renders REVIEW as a link when a job awaits review', () => {
        renderTopBar(buildNavItems({ firstReviewJobId: 6, reviewCount: 1 }));
        expect(screen.getByRole('link', { name: /review/i })).toHaveAttribute(
            'href',
            '/review/6',
        );
    });
});

describe('SvTopBar buttons', () => {
    it('fires onManualClick when the MANUAL button is pressed', () => {
        const onManualClick = vi.fn();
        renderTopBar(buildNavItems({}), { onManualClick });

        fireEvent.click(screen.getByRole('button', { name: /manual disc/i }));

        expect(onManualClick).toHaveBeenCalledTimes(1);
    });

    it('fires onVersionClick when the version string is pressed', () => {
        const onVersionClick = vi.fn();
        renderTopBar(buildNavItems({}), { onVersionClick });

        fireEvent.click(screen.getByTestId('sv-topbar-version'));

        expect(onVersionClick).toHaveBeenCalledTimes(1);
    });

    it('renders the version as plain text when onVersionClick is omitted', () => {
        renderTopBar();

        expect(screen.queryByTestId('sv-topbar-version')).not.toBeInTheDocument();
        expect(screen.getByText(/v0\.0\.0-test/)).toBeInTheDocument();
    });
});

// #967: below md the nav and MANUAL / IMPORT fold into a menu sheet. jsdom has
// no media queries, so these cover the sheet's behaviour, not the breakpoint.
describe('SvTopBar mobile menu', () => {
    it('is closed until the menu button opens it', () => {
        renderTopBar();
        const btn = screen.getByTestId('sv-menu-btn');
        expect(btn).toHaveAttribute('aria-expanded', 'false');
        expect(screen.queryByTestId('sv-mobile-menu')).not.toBeInTheDocument();

        fireEvent.click(btn);
        expect(btn).toHaveAttribute('aria-expanded', 'true');
        expect(screen.getByTestId('sv-mobile-menu')).toBeInTheDocument();
        expect(screen.getByTestId('sv-menu-history')).toHaveAttribute('href', '/history');
    });

    it('runs IMPORT and MANUAL from the sheet and closes it', () => {
        const onImportClick = vi.fn();
        const onManualClick = vi.fn();
        renderTopBar(buildNavItems({}), { onImportClick, onManualClick });

        fireEvent.click(screen.getByTestId('sv-menu-btn'));
        fireEvent.click(screen.getByTestId('sv-menu-import'));
        expect(onImportClick).toHaveBeenCalledOnce();
        expect(screen.queryByTestId('sv-mobile-menu')).not.toBeInTheDocument();

        fireEvent.click(screen.getByTestId('sv-menu-btn'));
        fireEvent.click(screen.getByTestId('sv-menu-manual'));
        expect(onManualClick).toHaveBeenCalledOnce();
        expect(screen.queryByTestId('sv-mobile-menu')).not.toBeInTheDocument();
    });

    it('closes on Escape and returns focus to the menu button', () => {
        renderTopBar();
        const btn = screen.getByTestId('sv-menu-btn');
        fireEvent.click(btn);
        fireEvent.keyDown(document, { key: 'Escape' });
        expect(screen.queryByTestId('sv-mobile-menu')).not.toBeInTheDocument();
        expect(btn).toHaveFocus();
    });

    it('points aria-controls at the sheet only while it exists', () => {
        renderTopBar();
        const btn = screen.getByTestId('sv-menu-btn');
        expect(btn).not.toHaveAttribute('aria-controls');
        fireEvent.click(btn);
        expect(btn).toHaveAttribute('aria-controls', 'sv-mobile-menu');
    });

    it('closes on a tap outside the header but not inside it', () => {
        renderTopBar();
        fireEvent.click(screen.getByTestId('sv-menu-btn'));
        fireEvent.pointerDown(screen.getByTestId('sv-mobile-menu'));
        expect(screen.getByTestId('sv-mobile-menu')).toBeInTheDocument();
        fireEvent.pointerDown(document.body);
        expect(screen.queryByTestId('sv-mobile-menu')).not.toBeInTheDocument();
    });

    it('closes when a menu link navigates, and on a tap of the current page', () => {
        renderTopBar();
        fireEvent.click(screen.getByTestId('sv-menu-btn'));
        fireEvent.click(screen.getByTestId('sv-menu-history'));
        expect(screen.queryByTestId('sv-mobile-menu')).not.toBeInTheDocument();

        // Now on /history: tapping HISTORY again changes no route but still closes.
        fireEvent.click(screen.getByTestId('sv-menu-btn'));
        fireEvent.click(screen.getByTestId('sv-menu-history'));
        expect(screen.queryByTestId('sv-mobile-menu')).not.toBeInTheDocument();
    });
});
