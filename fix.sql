UPDATE clockyn_dev.support_faq
SET question = REPLACE(question, 'Count Basis', 'Target Basis'),
    answer   = REPLACE(answer,   'Count Basis', 'Target Basis')
WHERE question LIKE '%Count Basis%' OR answer LIKE '%Count Basis%';