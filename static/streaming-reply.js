import { describeArtifact } from './artifacts.js';

const opener = /^( {0,3})(`{3,}(?!`)|~{3,}(?!~))(.*)$/;
const possibleFence = /^ {0,3}(`+|~+)[ \t]*$/;
const markdownPreviewLimit = 8192;

function openingFence(line) {
  const begin = opener.exec(line);
  return begin && (begin[2][0] !== '`' || !begin[3].includes('`')) ? begin : null;
}

function growText(node, text) {
  if (node.length > text.length) node.deleteData(text.length, node.length - text.length);
  else if (node.length < text.length) node.appendData(text.slice(node.length));
}

export function createStreamingReply(target, messageKey, { initial, render, updateArtifacts, follow }) {
  const chunks = [initial];
  const artifacts = [];
  let position = 0;
  let frame = 0;
  let started = false;
  let endedWithCR = false;
  let line = '';
  let prose = '';
  let activeProse;
  let fence;
  let artifactsChanged = false;

  function drawProse(text) {
    if (!activeProse) {
      const paragraph = document.createElement('p');
      paragraph.className = 'tw-whitespace-pre-wrap tw-break-words';
      activeProse = document.createTextNode('');
      paragraph.append(activeProse);
      target.append(paragraph);
    }
    growText(activeProse, text);
  }

  function settleProse() {
    if (prose.length > markdownPreviewLimit) {
      // Keep large live paragraphs cheap. The final reply renderer handles all Markdown.
      drawProse(prose);
    } else {
      activeProse?.parentElement.remove();
      if (prose.trim()) {
        const fragment = document.createElement('div');
        render(fragment, prose);
        target.append(...fragment.childNodes);
      }
    }
    activeProse = null;
    prose = '';
  }

  function drawCode(tail) {
    const code = fence.code + tail.replace(fence.indent, '');
    if (!code) return;
    if (!fence.artifact) {
      fence.artifact = describeArtifact(fence.info, code.slice(0, 160), messageKey, fence.position);
      if (fence.artifact) {
        fence.preview?.parentElement.closest('pre').remove();
        artifacts.push(fence.artifact);
        artifactsChanged = true;
      }
    }
    if (fence.artifact) {
      if (fence.artifact.code !== code) {
        fence.artifact.code = code;
        artifactsChanged = true;
      }
      return;
    }
    if (!fence.preview) {
      const pre = document.createElement('pre');
      const inline = document.createElement('code');
      fence.preview = document.createTextNode('');
      inline.append(fence.preview);
      pre.append(inline);
      target.append(pre);
    }
    growText(fence.preview, code);
  }

  function finishLine(value) {
    if (fence) {
      const marker = possibleFence.exec(value)?.[1];
      if (marker?.[0] === fence.marker[0] && marker.length >= fence.marker.length) {
        fence.code = fence.code.slice(0, -1);
        drawCode('');
        fence = null;
      } else fence.code += `${value.replace(fence.indent, '')}\n`;
      return;
    }
    const begin = openingFence(value);
    if (begin) {
      settleProse();
      fence = { marker: begin[2], info: begin[3], indent: new RegExp(`^ {0,${begin[1].length}}`), code: '', position: position++ };
    } else {
      prose += `${value}\n`;
      if (!value.trim()) settleProse();
    }
  }

  function flush() {
    frame = 0;
    let incoming = chunks.join('');
    chunks.length = 0;
    if (!started) {
      target.replaceChildren();
      started = true;
    }
    if (endedWithCR && incoming.startsWith('\n')) incoming = incoming.slice(1);
    endedWithCR = incoming.endsWith('\r');
    const lines = incoming.replace(/\r\n?/g, '\n').split('\n');
    lines[0] = line + lines[0];
    line = lines.pop();
    for (const completeLine of lines) finishLine(completeLine);

    if (fence) {
      const marker = possibleFence.exec(line)?.[1];
      drawCode(marker?.[0] === fence.marker[0] ? '' : line);
    } else {
      const tail = possibleFence.test(line) || openingFence(line) ? '' : line;
      if (prose || tail || activeProse) drawProse(prose + tail);
    }
    if (artifactsChanged) {
      updateArtifacts(artifacts);
      artifactsChanged = false;
    }
    follow();
  }

  return {
    append(text) {
      if (!text) return;
      chunks.push(text);
      if (!frame) frame = requestAnimationFrame(flush);
    },
    dispose() {
      if (frame) cancelAnimationFrame(frame);
      frame = 0;
      chunks.length = 0;
    }
  };
}
