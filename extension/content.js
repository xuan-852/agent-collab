(() => {
  if (window.__geminiWebBridgeLoaded) return;
  window.__geminiWebBridgeLoaded = true;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function isVisible(el) {
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  }

  function findEditor() {
    const selectors = [
      'rich-textarea .ql-editor[contenteditable="true"]',
      'div.ql-editor[contenteditable="true"]',
      'rich-textarea [contenteditable="true"]',
      '[role="textbox"][contenteditable="true"]',
      'textarea[aria-label*="Gemini"]',
      'textarea',
    ];
    for (const sel of selectors) {
      const el = [...document.querySelectorAll(sel)].find(isVisible);
      if (el) return el;
    }
    return null;
  }

  function findSendButton() {
    const selectors = [
      'button[data-test-id="send-button"]',
      'button.send-button',
      'button[aria-label*="发送"]',
      'button[aria-label*="Send"]',
      'button[mattooltip*="发送"]',
      'button[mattooltip*="Send"]',
    ];
    for (const sel of selectors) {
      const btn = [...document.querySelectorAll(sel)].find(isVisible);
      if (btn) return btn;
    }
    return null;
  }

  function isStopButtonVisible() {
    const selectors = [
      'button[aria-label*="停止"]',
      'button[aria-label*="Stop"]',
      'button[data-test-id="stop-button"]',
      '.stop-button',
    ];
    return selectors.some((sel) => [...document.querySelectorAll(sel)].some(isVisible));
  }

  function isButtonEnabled(btn) {
    if (!btn) return false;
    if (btn.disabled) return false;
    const ariaDisabled = btn.getAttribute('aria-disabled');
    return ariaDisabled !== 'true';
  }

  function setEditorText(editor, text) {
    editor.focus();
    if (editor.tagName === 'TEXTAREA') {
      editor.value = text;
      editor.dispatchEvent(new Event('input', { bubbles: true }));
      editor.dispatchEvent(new Event('change', { bubbles: true }));
      return;
    }

    editor.replaceChildren();
    const lines = String(text || '').split('\n');
    for (const line of lines) {
      const p = document.createElement('p');
      if (line.length === 0) {
        p.appendChild(document.createElement('br'));
      } else {
        p.textContent = line;
      }
      editor.appendChild(p);
    }

    editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
    editor.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function base64ToFile(att) {
    const bin = atob(att.base64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) {
      bytes[i] = bin.charCodeAt(i);
    }
    return new File([bytes], att.name, { type: att.mimeType || 'application/octet-stream' });
  }

  function countAttachmentPreviews() {
    const selectors = [
      'uploader-file-preview',
      'file-preview',
      '[data-test-id*="file-preview"]',
      '.file-preview',
      '.attachment-preview',
      'mat-chip',
      'button[aria-label*="移除"]',
      'button[aria-label*="Remove"]',
      'button[aria-label*="取消"]',
      'button[aria-label^="close " i]',
      '[role="button"][aria-label^="close " i]',
    ];
    return document.querySelectorAll(selectors.join(', ')).length;
  }

  async function waitForAttachmentPreview(beforeCount) {
    const deadline = Date.now() + 3_000;
    do {
      if (countAttachmentPreviews() > beforeCount) return true;
      await sleep(150);
    } while (Date.now() < deadline);
    return countAttachmentPreviews() > beforeCount;
  }

  async function tryAttachFiles(editor, attachments) {
    if (!attachments || attachments.length === 0) return true;
    const beforeCount = countAttachmentPreviews();
    const dt = new DataTransfer();
    for (const att of attachments) {
      dt.items.add(base64ToFile(att));
    }

    const dropTarget =
      editor.closest('input-area-v2, input-container, .input-area-container, .text-input-field') || editor;

    // Try dragenter -> dragover -> drop on dropTarget
    editor.focus();
    for (const type of ['dragenter', 'dragover', 'drop']) {
      dropTarget.dispatchEvent(
        new DragEvent(type, {
          bubbles: true,
          cancelable: true,
          dataTransfer: dt,
        })
      );
    }
    if (await waitForAttachmentPreview(beforeCount)) return true;

    // Try paste on editor
    const pasteEvent = new ClipboardEvent('paste', {
      bubbles: true,
      cancelable: true,
      clipboardData: dt,
    });
    editor.dispatchEvent(pasteEvent);
    if (await waitForAttachmentPreview(beforeCount)) return true;

    // Try hidden file input directly
    const fileInput = [...document.querySelectorAll('input[type="file"]')].pop();
    if (fileInput) {
      try {
        fileInput.files = dt.files;
        fileInput.dispatchEvent(new Event('change', { bubbles: true }));
        if (await waitForAttachmentPreview(beforeCount)) return true;
      } catch {
        // Browser blocked programmatic FileList assignment
      }
    }

    return false;
  }

  function getCenterRect(el) {
    const r = el.getBoundingClientRect();
    return {
      x: Math.round(r.left + r.width / 2),
      y: Math.round(r.top + r.height / 2),
      label: (el.innerText || el.getAttribute('aria-label') || el.tagName || '').trim().slice(0, 80),
    };
  }

  function findPlusButton() {
    const plusSelectors = [
      'button[aria-label*="打开文件上传菜单"]',
      'button[aria-label*="Open upload file menu"]',
      'button[aria-label*="Upload"]',
      'button[aria-label*="上传"]',
      'button[aria-label*="添加"]',
      'button[aria-label*="Add"]',
      'uploader button',
      'button[data-test-id*="upload"]',
    ];
    for (const sel of plusSelectors) {
      const btn = [...document.querySelectorAll(sel)].find(isVisible);
      if (btn) return btn;
    }
    const container = findEditor()?.closest('input-area-v2, input-container, .input-area-container') || document;
    return [...container.querySelectorAll('button')].find(
      (b) => isVisible(b) && /\badd\b|^\+$/i.test((b.innerText || '').trim())
    );
  }

  function findUploadMenuItem(excludeEl) {
    const overlaySelectors = [
      '.cdk-overlay-container [role="menuitem"]',
      '.cdk-overlay-container button',
      '.cdk-overlay-container [role="button"]',
      '[role="menu"] [role="menuitem"]',
      '[role="menu"] button',
      'mat-action-list button',
    ];
    const candidates = [];
    for (const sel of overlaySelectors) {
      for (const el of document.querySelectorAll(sel)) {
        if (el !== excludeEl && isVisible(el) && !candidates.includes(el)) {
          candidates.push(el);
        }
      }
    }
    const uploadItem = candidates.find((el) =>
      /上传文件|从计算机上传|upload\s*file/i.test((el.innerText || el.getAttribute('aria-label') || '').trim())
    );
    return {
      uploadItem,
      visibleLabels: candidates
        .map((el) => (el.innerText || el.getAttribute('aria-label') || '').trim())
        .filter(Boolean)
        .slice(0, 10),
    };
  }

  function getResponseElements() {
    const candidates = [
      ...document.querySelectorAll('model-response'),
      ...document.querySelectorAll('.model-response-text'),
      ...document.querySelectorAll('message-content'),
    ];
    // Prefer top-level model-response if available
    const modelResponses = [...document.querySelectorAll('model-response')];
    if (modelResponses.length > 0) return modelResponses;
    return candidates;
  }

  function extractResponseText(el) {
    if (!el) return '';
    const contentEl =
      el.querySelector('message-content .markdown') ||
      el.querySelector('message-content') ||
      el.querySelector('.markdown') ||
      el;
    return (contentEl.innerText || contentEl.textContent || '').trim();
  }

  async function waitForSendAndReply(prevCount, prevLastText, autoSend, timeoutMs) {
    const start = Date.now();

    if (autoSend) {
      // Wait briefly for send button to become enabled (especially if files are uploading)
      let clicked = false;
      for (let i = 0; i < 40; i++) {
        const btn = findSendButton();
        if (btn && isButtonEnabled(btn)) {
          btn.click();
          clicked = true;
          break;
        }
        await sleep(250);
      }
      if (!clicked) {
        const editor = findEditor();
        if (editor) {
          editor.dispatchEvent(
            new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true })
          );
        }
      }
    }

    // Wait for a new response or text change
    let latestEl = null;
    while (Date.now() - start < timeoutMs) {
      const responses = getResponseElements();
      if (responses.length > prevCount) {
        latestEl = responses[responses.length - 1];
        break;
      }
      if (responses.length > 0) {
        const last = responses[responses.length - 1];
        const txt = extractResponseText(last);
        if (txt && txt !== prevLastText && isStopButtonVisible()) {
          latestEl = last;
          break;
        }
      }
      await sleep(300);
    }

    if (!latestEl) {
      throw new Error('Timed out waiting for Gemini to start replying.');
    }

    // Wait for streaming to complete (no stop button + text stable for 1.8s)
    let lastText = '';
    let stableSince = 0;

    while (Date.now() - start < timeoutMs) {
      const responses = getResponseElements();
      if (responses.length > 0) {
        latestEl = responses[responses.length - 1];
      }
      const currentText = extractResponseText(latestEl);
      const generating = isStopButtonVisible();

      if (currentText !== lastText) {
        lastText = currentText;
        stableSince = Date.now();
      }

      if (!generating && currentText.length > 0 && Date.now() - stableSince >= 1800) {
        return {
          ok: true,
          reply: currentText,
          durationMs: Date.now() - start,
        };
      }

      await sleep(350);
    }

    if (lastText) {
      return {
        ok: true,
        reply: `${lastText}\n\n[Note: Reply may be partial because timeout was reached.]`,
        durationMs: Date.now() - start,
      };
    }

    throw new Error('Timed out waiting for Gemini reply to complete.');
  }

  let pendingBaseline = { prevCount: 0, prevLastText: '' };

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg?.type === 'PING_GEMINI_BRIDGE') {
      sendResponse({ ok: true });
      return false;
    }

    if (msg?.type === 'GET_PLUS_BUTTON_RECT') {
      const btn = findPlusButton();
      if (!btn) {
        sendResponse({ ok: false, error: 'Could not find Gemini "+" upload button.' });
      } else {
        sendResponse({ ok: true, rect: getCenterRect(btn) });
      }
      return false;
    }

    if (msg?.type === 'GET_UPLOAD_MENU_ITEM_RECT') {
      const plusBtn = findPlusButton();
      const { uploadItem, visibleLabels } = findUploadMenuItem(plusBtn);
      if (!uploadItem) {
        sendResponse({
          ok: false,
          error: `Could not find "上传文件 / Upload file" in overlay menu. Visible items: ${JSON.stringify(visibleLabels)}`,
        });
      } else {
        sendResponse({ ok: true, rect: getCenterRect(uploadItem), visibleLabels });
      }
      return false;
    }

    if (msg?.type === 'GET_LATEST_GEMINI_REPLY') {
      const responses = getResponseElements();
      if (responses.length === 0) {
        sendResponse({ ok: false, error: 'No Gemini responses found on this page.' });
        return false;
      }
      const reply = extractResponseText(responses[responses.length - 1]);
      sendResponse({ ok: true, reply });
      return false;
    }

    if (msg?.type === 'PREPARE_AND_SEND_GEMINI') {
      (async () => {
        try {
          const editor = findEditor();
          if (!editor) {
            sendResponse({ ok: false, error: 'Could not find Gemini input box on this page.' });
            return;
          }

          const responses = getResponseElements();
          pendingBaseline = {
            prevCount: responses.length,
            prevLastText: responses.length > 0 ? extractResponseText(responses[responses.length - 1]) : '',
          };

          if (msg.message) {
            setEditorText(editor, msg.message);
          }

          if (Array.isArray(msg.attachments) && msg.attachments.length > 0) {
            const attached = await tryAttachFiles(editor, msg.attachments);
            if (!attached) {
              sendResponse({ ok: false, needsDebuggerUpload: true });
              return;
            }
          }

          const result = await waitForSendAndReply(
            pendingBaseline.prevCount,
            pendingBaseline.prevLastText,
            msg.autoSend !== false,
            msg.timeoutMs || 300_000
          );
          sendResponse(result);
        } catch (err) {
          sendResponse({ ok: false, error: err?.message || String(err) });
        }
      })();
      return true;
    }

    if (msg?.type === 'FINISH_SEND_AND_WAIT_GEMINI') {
      (async () => {
        try {
          await sleep(1200);
          const result = await waitForSendAndReply(
            pendingBaseline.prevCount,
            pendingBaseline.prevLastText,
            msg.autoSend !== false,
            msg.timeoutMs || 300_000
          );
          sendResponse(result);
        } catch (err) {
          sendResponse({ ok: false, error: err?.message || String(err) });
        }
      })();
      return true;
    }
  });
})();
