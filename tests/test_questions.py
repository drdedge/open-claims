from eval.questions import serious

def test_only_a_shown_undisclosed_change_to_a_headline_sentence_is_serious():
    paper = 'Abstract. Rate control improved significantly (P = 0.03).\nResults follow.'
    yes = dict(shown='yes', proof='CI includes 1', headline='yes', headline_quote='Rate control improved significantly  (P = 0.03).', changes='yes', disclosed='no')
    assert serious(yes, paper)
    for k, v in (('shown', 'cant_tell'), ('headline', 'no'), ('changes', 'cant_tell'), ('disclosed', 'yes'), ('proof', ''), ('headline_quote', 'A sentence that is not in the paper.')):
        assert not serious({**yes, k: v}, paper)
