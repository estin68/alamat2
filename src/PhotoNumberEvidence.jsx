import { PHOTO_SURFACES } from './addressApi.js';

const ASSOCIATION_LABELS = { target: '本户', uncertain: '归属待核对', neighbor: '邻户' };

export default function PhotoNumberEvidence({ candidates, onChoose }) {
  if (!candidates?.length) return null;
  const showLocalCandidate = onChoose && candidates.some(({ source }) => source === 'local_ocr' || source === 'facade_transcription');
  return (
    <details className="photo-number-evidence" open={showLocalCandidate ? true : undefined}>
      <summary>查看 {candidates.length} 条号码线索</summary>
      <ul>
        {candidates.map(({ number, literal, alternate, surface, association, role, readFromCrop, cropRejected, image, source }, index) => (
          <li key={index}>
            <img src={image} alt={source === 'local_ocr' ? '本地 OCR 号码局部' : `${PHOTO_SURFACES[surface]}局部`} loading="lazy" />
            <div>
              <strong>{literal || number || '未读清'}{alternate ? ` / ${alternate}` : ''}</strong>
              <span>{source === 'local_ocr' ? '本地 OCR' : PHOTO_SURFACES[surface]} · {role === 'other_text' ? '其他数字' : ASSOCIATION_LABELS[association]}</span>
              {cropRejected ? <span>局部复读已排除</span> : readFromCrop ? (
                <span>{source === 'local_ocr' ? '原色和灰度读数一致' : '局部已复读'}</span>
              ) : null}
              {alternate ? <span className="address-error">两次读号不一致</span> : null}
              {onChoose && number && readFromCrop && !cropRejected && !alternate && association !== 'neighbor' && role === 'address_mark' ? (
                <button type="button" className="button compact" onClick={() => onChoose(number)}>填入待核对</button>
              ) : null}
            </div>
          </li>
        ))}
      </ul>
    </details>
  );
}
