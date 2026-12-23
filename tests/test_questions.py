from eval.questions import changes, serious

PAPER = 'Abstract. Rate control improved significantly (P = 0.03).\nResults follow.'
ANSWERS = dict(shown='yes', proof='CI includes 1', headline='yes', headline_quote='Rate control improved significantly  (P = 0.03).',
               kind='p_value', reported='P = 0.03', corrected='0.057', disclosed='no')

def test_only_a_shown_undisclosed_change_to_a_headline_sentence_is_serious():
    assert serious(ANSWERS, PAPER)
    for k, v in (('shown', 'cant_tell'), ('headline', 'no'), ('disclosed', 'yes'), ('proof', ''), ('corrected', ''),
                 ('headline_quote', 'A sentence that is not in the paper.')):
        assert not serious({**ANSWERS, k: v}, PAPER)

def change(kind, reported, corrected, sentence='The yield was 45% in all runs.'):
    return changes(dict(kind=kind, reported=reported, corrected=corrected, headline_quote=sentence))

def test_rounding_and_loose_wording_do_not_count():
    assert change('number', '55.6', '55.556') == 'no'                       # rounding
    assert change('number', '45', '43') == 'no' and change('number', '45', '30') == 'yes'
    assert change('number', '10', '6.17', 'Conductance was tuned over an order of magnitude.') == 'no'
    assert change('number', '10', '1.5', 'Conductance was tuned over an order of magnitude.') == 'yes'
    assert change('number', '100', '170', 'There was about a hundred times more.') == 'no'
    assert change('p_value', '0.03', '0.04') == 'no' and change('p_value', '0.03', '0.057') == 'yes'
    assert change('wording', 'x', 'y') == 'no' and change('number', '', '3') == 'cant_tell'

def test_an_interval_that_includes_one_cannot_carry_a_significant_claim():
    assert change('ratio_interval', 'OR 1.64', '0.90 2.99', 'Mg was superior to placebo.') == 'yes'
    assert change('ratio_interval', 'OR 1.64', '0.90 2.99', 'The difference was not significant.') == 'no'
    assert change('ratio_interval', 'OR 2.0', '1.2 3.4', 'Mg significantly improved rhythm.') == 'no'
