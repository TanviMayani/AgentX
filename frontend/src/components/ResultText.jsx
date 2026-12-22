/**
 * Renders a simple Markdown-like result text with headings and bullets.
 */
export default function ResultText({ text, className = "" }) {
  if (!text) return null;
  const lines = String(text).split("\n");
  const blocks = [];
  let bullets = [];

  const flushBullets = () => {
    if (bullets.length === 0) return;
    blocks.push(
      <ul key={`list-${blocks.length}`} className="result-list">
        {bullets.map((item, idx) => (
          <li key={idx}>{item}</li>
        ))}
      </ul>
    );
    bullets = [];
  };

  lines.forEach((raw, idx) => {
    const line = raw.trim();
    if (!line) {
      flushBullets();
      return;
    }
    const bulletMatch = line.match(/^[-*]\s+(.*)$/);
    if (bulletMatch) {
      bullets.push(bulletMatch[1]);
      return;
    }
    flushBullets();
    const headingMatch = line.match(/^#{1,6}\s+(.*)$/);
    if (headingMatch) {
      blocks.push(
        <h4 key={idx} className="result-subheading">
          {headingMatch[1]}
        </h4>
      );
      return;
    }
    blocks.push(
      <p key={idx} className="result-line">
        {line}
      </p>
    );
  });
  flushBullets();

  return (
    <div className={`execution-answer result-text ${className}`.trim()}>
      {blocks}
    </div>
  );
}
