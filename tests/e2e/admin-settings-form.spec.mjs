//
// tests/e2e/admin-settings-form.spec.mjs
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Settings page: two-column grid, explicit Apply, rejected save, session slider and number field a11y.
// Replaces admin_flow.mjs lines 1263-1339. Own gateway: the story changes docs_public and session_max_days.
import { expect, test } from "./support/fixtures.mjs";
import { freshGateway } from "./support/fresh.mjs";
import { expectedStatus, trackProblems } from "./support/problems.mjs";
test.describe("settings form @settings", () => {
	const fresh = freshGateway("default");
	test("session range has red thumbs and a complete readable scale on desktop and phones", async ({ browser }) => {
		const { context, page } = await fresh.newPage(browser);
		try {
			await page.goto("/ui/settings");
			const slider = page.getByRole("slider", { name: "GUI session (days)", exact: true });
			for (const width of [1280, 390, 320]) {
				await page.setViewportSize({ width, height: 844 });
				for (const theme of ["light", "dark"]) {
					await page.evaluate((value) => document.documentElement.dataset.bsTheme = value, theme);
					await expect(page.locator(".setting-range-scale span")).toHaveText(["1", "2", "3", "4", "5", "6", "7", "Unlimited"]);
					await expect(slider).toHaveCSS("accent-color", "rgb(136, 23, 26)");
					const shape = await slider.evaluate((node) => {
						const scale = node.parentElement.querySelector(".setting-range-scale");
						const labels = Array.from(scale.children, (label) => label.getBoundingClientRect());
						return { ticks: getComputedStyle(scale, "::before").backgroundImage,
							overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
							labels: labels.map((label) => label.width > 0), rectangles: labels.map((label) => [label.left, label.right, label.top, label.bottom]),
							overlap: labels.some((label, index) => index > 0 && label.left < labels[index - 1].right
								&& label.top < labels[index - 1].bottom && label.bottom > labels[index - 1].top) };
					});
					// Native range pseudo-elements are not exposed consistently by getComputedStyle; verify the painted thumb.
					const redPixels = await page.evaluate(async (bytes) => {
						const image = await createImageBitmap(new Blob([Uint8Array.from(bytes)], { type: "image/png" }));
						const canvas = document.createElement("canvas");
						canvas.width = image.width; canvas.height = image.height;
						const drawing = canvas.getContext("2d"); drawing.drawImage(image, 0, 0);
						const pixels = drawing.getImageData(0, 0, image.width, image.height).data;
						let count = 0;
						for (let index = 0; index < pixels.length; index += 4) if (pixels[index] === 136 && pixels[index + 1] === 23 && pixels[index + 2] === 26) count++;
						image.close();
						return count;
					}, Array.from(await slider.screenshot()));
					expect(redPixels).toBeGreaterThan(20);
					expect(shape.ticks).toContain("repeating-linear-gradient");
					expect(shape.overflow).toBeLessThanOrEqual(0);
					expect(shape.labels).toEqual(Array(8).fill(true));
					expect(shape.overlap, JSON.stringify({ width, theme, rectangles: shape.rectangles })).toBe(false);
				}
			}
		} finally { await context.close(); }
	});
	test('first focused input enables Apply without saving and trust changes confirm only at Apply', async ({ browser }) => {
		const { context, page } = await fresh.newPage(browser);
		try {
			await page.goto('/ui/settings');
			const apply = page.locator('#settings-apply');
			const header = page.locator('#setting-forwarded_header');
			await expect(header).toBeVisible();
			const before = await header.inputValue();
			await header.fill('X-Client-IP');
			await expect(header).toBeFocused();
			await expect(apply).toBeEnabled();
			expect((await (await context.request.get(`${fresh.gateway.base}/admin/api/settings`)).json()).settings.forwarded_header).toBe(before);
			await header.fill(before);
			await expect(apply).toBeDisabled();
			await page.locator('#setting-trusted_proxies').fill('127.0.0.1');
			await expect(apply).toBeEnabled();
			await expect(page.locator('#confirm-modal')).toBeHidden();
			await apply.click();
			await expect(page.locator('#confirm-modal')).toBeVisible();
			await page.locator('#confirm-cancel').click();
			await expect(page.locator('#confirm-modal')).toBeHidden();
			await expect(page.locator('#setting-trusted_proxies')).toHaveValue('127.0.0.1');
			await expect(apply).toBeEnabled();
		} finally { await context.close(); }
	});
	test("settings grid, explicit Apply and invalid save revert; session slider, number field a11y and no restart notice @settings", async ({ browser, browserName }) => {
		const { context, page } = await fresh.newPage(browser, { viewport: { width: 1280, height: 800 } });
		try {
			const base = fresh.gateway.base;
			const tracked = trackProblems(page, browserName, base);
			const sessionWrites = [];
			const settingsWrites = [];
			page.on("request", (request) => {
				if (request.url() === `${base}/admin/api/settings` && request.method() === "PUT") {
					const payload = request.postDataJSON();
					settingsWrites.push(payload);
					if (Object.hasOwn(payload, "session_max_days")) sessionWrites.push(payload.session_max_days);
				}
			});
			const toastText = async () => (await page.locator("#toast-region").innerText()).trim();
			await page.goto("/ui/settings");
			await page.waitForSelector("#setting-docs_public");
			const sessionSlider = page.getByRole("slider", { name: "GUI session (days)", exact: true });
			const sessionValue = page.locator("#setting-session_max_days-value");
			const apply = page.locator("#settings-apply");
			await expect(apply).toBeDisabled();
			await expect(page.locator("main")).not.toContainText("Changes are saved automatically.");
			await expect(sessionSlider).toHaveAttribute("min", "1");
			await expect(sessionSlider).toHaveAttribute("max", "8");
			await expect(sessionSlider).toHaveAttribute("step", "1");
			await expect(sessionSlider).toHaveValue("1");
			await expect(sessionSlider).toHaveAttribute("aria-valuetext", "1 day");
			await expect(sessionValue).toHaveText("1 day");
			await expect(sessionValue).toHaveAttribute("for", "setting-session_max_days");
			await expect(sessionSlider).toHaveAttribute("aria-describedby", "setting-session_max_days-help");
			await expect(page.locator("#setting-session_max_days-help")).toContainText("Unlimited");
			await expect(page.locator('#setting-log_level, [name="log_level"]'), "environment-only log level has no GUI control").toHaveCount(0);
			await expect(page.getByLabel("Log level", { exact: true }), "log level is not an editable setting").toHaveCount(0);
			// Cards in the same .settings-grid row share one height.
			const rows = await page.evaluate(() => {
				const byTop = new Map();
				for (const card of document.querySelectorAll(".settings-grid > .card")) {
					const box = card.getBoundingClientRect();
					const key = Math.round(box.top);
					if (!byTop.has(key)) byTop.set(key, []);
					byTop.get(key).push(Math.round(box.height));
				}
				return [...byTop.values()];
			});
			expect(rows.map((r) => r.length), `Settings has two rows of two cards ${JSON.stringify(rows)}`).toEqual([2, 2]);
			for (const r of rows) expect(Math.max(...r) - Math.min(...r), `settings cards in one row share the same height ${JSON.stringify(rows)}`).toBeLessThanOrEqual(1);
			const before = await page.isChecked("#setting-docs_public");
			await page.locator("#setting-docs_public").setChecked(!before);
			await expect(apply).toBeEnabled();
			expect((await (await context.request.get(`${base}/admin/api/settings`)).json()).settings.docs_public, "edit is not applied yet").toBe(before);
			expect(settingsWrites, "edits make no implicit PUT").toEqual([]);
			await page.locator("#setting-docs_public").setChecked(before);
			await expect(apply).toBeDisabled();
			await expect(page.locator("#save-state")).not.toContainText("Unsaved");
			await page.locator("#setting-docs_public").setChecked(!before);
			await apply.click();
			await page.waitForFunction(() => document.getElementById("toast-region").textContent.includes("saved"), null, { timeout: 8000 });
			expect(await toastText(), "docs toggle is saved by Apply").toContain("saved");
			expect((await fetch(`${base}/docs`)).status === 200, "docs toggle active after Apply").toBe(!before);
			await expect(apply).toBeDisabled();
			expect(sessionWrites, "initial session rendering does not autosave").toEqual([]);
           // Trust settings ask for confirmation at Apply, never while typing.
			const invalidAutosaveStart = tracked.problems.length;
			await page.locator("#setting-trusted_proxies").fill("not-an-ip");
           await page.locator("#setting-trusted_proxies").dispatchEvent("change");
           await expect(page.locator('#confirm-modal')).toBeHidden();
           await expect(apply).toBeEnabled();
           await apply.click();
           await page.waitForSelector("#confirm-modal.show");
           await page.click("#confirm-accept");
			await page.waitForFunction(() => document.querySelector("#toast-region .alert-danger"), null, { timeout: 8000 });
			await expect.poll(() => page.inputValue("#setting-trusted_proxies"), { message: "invalid Apply reverts the field", timeout: 8000 }).toBe("");
			// The toast is the visibility floor; the persistent alert is what survives it. No Retry here: the
			// per-key rollback already restored the committed value, so there is nothing left to resend.
			await page.waitForSelector("#save-error-general", { timeout: 8000 });
			expect(await page.locator("#save-error-general").innerText(), "a failed scalar save leaves a persistent alert at the section").toMatch(/was restored/);
			await expect(page.locator('#save-error-general button:has-text("Retry")'), "the general alert offers no Retry").toHaveCount(0);
			await expect(page.locator("#save-state"), '#save-state reads "Save failed" after a rejected save').toContainText("Save failed");
			// The rejected trusted_proxies Apply answered 400 on purpose.
			tracked.scrub(invalidAutosaveStart, expectedStatus(`${base}/admin/api/settings`, 400));
			// a11y: an out-of-range number field marks itself and references a non-empty error message. An invalid
			// value is never written to the draft, so nothing is saved beyond putting the original value back.
			const bindPortBefore = await page.inputValue("#setting-bind_port");
			await sessionSlider.press("End");
			await page.locator("#setting-bind_port").fill("10");
			await page.locator("#setting-bind_port").dispatchEvent("change");
			await expect(page.locator("#setting-bind_port"), "an out-of-range number field sets aria-invalid").toHaveAttribute("aria-invalid", "true");
			await expect(apply).toBeDisabled();
			expect((await (await context.request.get(`${base}/admin/api/settings`)).json()).settings.session_max_days, "invalid number prevents applying another valid edit").toBe(1);
			const fieldError = await page.evaluate(() => {
				const control = document.getElementById("setting-bind_port");
				const ids = (control.getAttribute("aria-describedby") || "").split(" ").filter(Boolean);
				return { ids, texts: ids.map((id) => document.getElementById(id)?.textContent.trim() || "") };
			});
			expect(fieldError.ids, `the field error is referenced ${JSON.stringify(fieldError)}`).toContain("setting-bind_port-error");
			expect(fieldError.texts.every(Boolean), `the field error is non-empty ${JSON.stringify(fieldError)}`).toBe(true);
			// A later valid value clears the marking again.
			await page.locator("#setting-bind_port").fill(bindPortBefore);
			await page.locator("#setting-bind_port").dispatchEvent("change");
			await expect.poll(() => page.getAttribute("#setting-bind_port", "aria-invalid"), { message: "a valid value clears aria-invalid again" }).toBeNull();
			await expect(apply).toBeEnabled();
            const saveSession = async (keys, days, position, text) => {
                await expect(page.locator('.setting-range-scale span')).toHaveText(['1', '2', '3', '4', '5', '6', '7', 'Unlimited']);
                await expect(sessionSlider).toHaveCSS('accent-color', 'rgb(136, 23, 26)');
				const saved = page.waitForResponse((response) => response.url() === `${base}/admin/api/settings`
					&& response.request().method() === "PUT" && response.request().postDataJSON().session_max_days === days);
				for (const key of keys) await sessionSlider.press(key);
				await expect(sessionSlider).toHaveValue(position);
				await expect(sessionSlider).toHaveAttribute("aria-valuetext", text);
				await expect(sessionValue).toHaveText(text);
				await apply.click();
				const response = await saved;
				expect(response.ok(), "keyboard session change applies successfully").toBe(true);
				expect((await response.json()).settings.session_max_days, "actual PUT maps the slider to the domain value").toBe(days);
				await expect.poll(async () => (await (await context.request.get(`${base}/admin/api/settings`)).json()).settings.session_max_days,
					{ message: "session duration persists in the settings API", timeout: 8000 }).toBe(days);
			};
			await saveSession(["End", "ArrowLeft"], 7, "7", "7 days");
			await expect(page.locator("#save-error-general"), "a successful scalar save clears the prior failure").toHaveCount(0);
			for (const [keys, days, position, text] of [[[], 7, "7", "7 days"], [["Home"], 1, "1", "1 day"], [["End"], 0, "8", "Unlimited"]]) {
				if (keys.length) await saveSession(keys, days, position, text);
				const writesBeforeReload = sessionWrites.length;
				await page.reload();
				await expect(sessionSlider).toHaveValue(position);
				await expect(sessionSlider).toHaveAttribute("aria-valuetext", text);
				await expect(sessionValue).toHaveText(text);
				expect(sessionWrites.length, "reloading a saved session duration does not save again").toBe(writesBeforeReload);
			}
			await expect(page.locator("#restart-notice"), "a settings change shows no restart notice").toHaveCount(0);
			expect(await page.locator("main").innerText(), "no restart wording anywhere on the page").not.toMatch(/restart/i);
			const settingsApi = await page.evaluate(async () => (await fetch("/admin/api/settings", { credentials: "same-origin" })).json());
			expect(settingsApi.settings.session_max_days, "Unlimited remains domain value 0 after reload").toBe(0);
			expect(Object.hasOwn(settingsApi.settings, "log_level"), "the settings API does not expose environment-only log level").toBe(false);
			expect("restart_required" in settingsApi, "no restart is pending").toBe(false);
			expect(tracked.problems, "no unexpected console errors, failed requests or dialogs").toEqual([]);
			expect([...tracked.external], "no request leaves the gateway").toEqual([]);
		} finally {
			await context.close();
		}
	});

	test("session slider locks during mocked failed PUT and preserves a programmatically queued choice @settings", async ({ browser, browserName }) => {
		const { context, page } = await fresh.newPage(browser);
		try {
			const base = fresh.gateway.base;
			const tracked = trackProblems(page, browserName, base);
			await page.goto("/ui/settings");
			const slider = page.getByRole("slider", { name: "GUI session (days)", exact: true });
			const output = page.locator("#setting-session_max_days-value");
			const readDays = async () => (await (await context.request.get(`${base}/admin/api/settings`)).json()).settings.session_max_days;
			const apply = page.locator("#settings-apply");
			await expect(slider).toBeVisible();
			const baseline = page.waitForResponse((response) => response.url() === `${base}/admin/api/settings`
				&& response.request().method() === "PUT" && response.request().postDataJSON().session_max_days === 7);
			await slider.press("End");
			await slider.press("ArrowLeft");
			await apply.click();
			expect((await baseline).ok()).toBe(true);
			await expect.poll(readDays).toBe(7);
			let heldRoute;
			await page.route("**/admin/api/settings", async (route) => {
				if (route.request().method() === "PUT" && route.request().postDataJSON().session_max_days === 0) {
					heldRoute = route;
				} else await route.continue();
			});
			const reject = async () => {
				await heldRoute.fulfill({ status: 500, json: { detail: "Session save rejected by test" } });
				heldRoute = null;
			};
			const failureStart = tracked.problems.length;
			await slider.press("End");
			await apply.click();
			await expect.poll(() => Boolean(heldRoute), { message: "Unlimited PUT is held before rejecting it" }).toBe(true);
			await expect(apply).toBeDisabled();
			await expect(apply).toHaveAttribute("aria-busy", "true");
			await expect(slider).toBeDisabled();
			await expect(page.locator("#setting-forwarded_header")).toBeDisabled();
			await expect(page.locator("#setting-docs_public")).toBeDisabled();
			await expect(output).toHaveText("Unlimited");
			await reject();
			await expect(page.locator("#save-error-general")).toContainText("was restored");
			await expect(slider).toHaveValue("7");
			await expect(slider).toHaveAttribute("aria-valuetext", "7 days");
			await expect(output).toHaveText("7 days");
			await expect.poll(readDays).toBe(7);
			await expect(slider).toBeEnabled();
			await expect(page.locator("#setting-forwarded_header")).toBeEnabled();
			tracked.scrub(failureStart, expectedStatus(`${base}/admin/api/settings`, 500));

			const queuedFailureStart = tracked.problems.length;
			await slider.press("End");
			await apply.click();
			await expect.poll(() => Boolean(heldRoute)).toBe(true);
			await expect(slider).toBeDisabled();
			// Disabled native controls cannot receive user edits; this separately checks synthetic events.
			await slider.evaluate((control) => { control.value = "1"; control.dispatchEvent(new Event("input", { bubbles: true })); control.dispatchEvent(new Event("change", { bubbles: true })); });
			await expect(output).toHaveText("1 day");
			const saved = page.waitForResponse((response) => response.url() === `${base}/admin/api/settings`
				&& response.request().method() === "PUT" && response.request().postDataJSON().session_max_days === 1);
			await reject();
			await expect(apply).toBeEnabled();
			await expect(apply).toHaveAttribute("aria-busy", "false");
			expect(await readDays(), "newer choice stays unapplied after the older request fails").toBe(7);
			await apply.click();
			expect((await saved).ok(), "newer queued choice saves on another deliberate Apply").toBe(true);
			await expect.poll(readDays).toBe(1);
			await expect(slider).toHaveValue("1");
			await expect(slider).toHaveAttribute("aria-valuetext", "1 day");
			await expect(output).toHaveText("1 day");
			await expect(page.locator("#save-error-general")).toHaveCount(0);
			tracked.scrub(queuedFailureStart, expectedStatus(`${base}/admin/api/settings`, 500));
			expect(tracked.problems, "only the deliberately rejected session PUTs fail").toEqual([]);
			expect([...tracked.external], "no request leaves the gateway").toEqual([]);
		} finally {
			await context.close();
		}
	});

	for (const applying of [false, true]) {
		test(`held Settings Apply locks text, slider and toggles; reconnect=${applying} @settings`, async ({ browser }) => {
			const { context, page } = await fresh.newPage(browser);
			try {
				await page.goto("/ui/settings");
				const apply = page.locator("#settings-apply");
				const slider = page.getByRole("slider", { name: "GUI session (days)", exact: true });
				const text = page.locator(applying ? "#setting-bind_port" : "#setting-forwarded_header");
				await expect(slider).toBeVisible();
				const baseline = (await (await context.request.get(`${fresh.gateway.base}/admin/api/settings`)).json()).settings;
				await page.evaluate(() => { window.__listenerReconnects = []; window.RCTReconnect = { applying: (target) => window.__listenerReconnects.push(target) }; });
				let held;
				await page.route("**/admin/api/settings", async (route) => {
					if (route.request().method() === "PUT") held = route;
					else await route.continue();
				});
				await slider.press("Home");
				await slider.press("ArrowRight");
				const next = applying ? String(baseline.bind_port + 1) : "X-Client-IP";
				await text.fill(next);
				// Apply's click blurs the text control and commits the last typed value before snapshotting.
               if (applying) {
                   await text.dispatchEvent("change");
                   await apply.click();
                   await page.locator("#confirm-modal.show").waitFor();
                   await page.locator("#confirm-accept").click();
               }
               else await apply.click();
				await expect.poll(() => Boolean(held)).toBe(true);
				expect(held.request().postDataJSON()[applying ? "bind_port" : "forwarded_header"]).toBe(applying ? Number(next) : next);
				await expect(apply).toHaveAttribute("aria-busy", "true");
				await expect(text).toBeDisabled();
				await expect(slider).toBeDisabled();
				await expect(page.locator("#setting-docs_public")).toBeDisabled();
				await page.keyboard.type("unsubmitted");
				await expect(text).toHaveValue(next);
				await held.fulfill({ json: { settings: { ...baseline, ...held.request().postDataJSON() }, applying } });
				if (applying) {
					await expect.poll(() => page.evaluate(() => window.__listenerReconnects.length)).toBe(1);
					await expect(apply).toHaveAttribute("aria-busy", "true");
					await expect(text).toBeDisabled();
					await expect(slider).toBeDisabled();
					await expect(page.locator("#setting-docs_public")).toBeDisabled();
				} else {
					await expect(apply).toHaveAttribute("aria-busy", "false");
					await expect(text).toBeEnabled();
					await expect(slider).toBeEnabled();
					await expect(page.locator("#setting-docs_public")).toBeEnabled();
				}
				await expect(text).toHaveValue(next);
			} finally { await context.close(); }
		});
	}

	for (const width of [320, 390, 1280]) {
		test(`Settings cards reflow at ${width}px and Apply follows the grid @settings`, async ({ browser }) => {
			const { context, page } = await fresh.newPage(browser, { viewport: { width, height: 800 } });
			try {
				await page.goto("/ui/settings");
				await expect(page.locator("#settings-sections > .card")).toHaveCount(4);
				const layout = await page.evaluate(() => {
					const rows = new Map();
					for (const card of document.querySelectorAll("#settings-sections > .card")) {
						const top = Math.round(card.getBoundingClientRect().top);
						rows.set(top, (rows.get(top) || 0) + 1);
					}
					return { rows: [...rows.values()], gridBottom: document.getElementById("settings-sections").getBoundingClientRect().bottom,
						applyTop: document.getElementById("settings-actions").getBoundingClientRect().top, overflow: document.documentElement.scrollWidth > innerWidth };
				});
				expect(layout.rows).toEqual(width < 768 ? [1, 1, 1, 1] : [2, 2]);
				expect(layout.applyTop).toBeGreaterThan(layout.gridBottom);
				expect(layout.overflow).toBe(false);
				await expect(page.locator("#settings-apply")).toBeDisabled();
			} finally { await context.close(); }
		});
	}
});
