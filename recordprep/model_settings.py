"""RecordPrep-owned shared Pi + active classification connection, not OCR."""
from ._model_store import serve
from ._model_schema import raw,pi_slot,direct_slot
from .classifier_reasoning import configured_effort

def resolve():
    from .paths import application_config_path,pi_settings_path
    paths={'config':application_config_path(),'pi':pi_settings_path()}; data=raw(paths['config'])
    profile={k:str(data.get('classifier_'+k) or '').strip() for k in ('api_url','model_id','api_key')}
    def replace(raw,target): raw['classifier_model_id']=target['model']
    classifier = direct_slot('classification','config',profile,replace,image=True)
    if not classifier.get('inactive'):
        effort = configured_effort(data)
        classifier['public']['reasoning']['requested'] = 'disabled' if effort == 'none' else effort
    return paths,[pi_slot(paths),classifier]

def main(): return serve('recordprep',resolve)
