"""Contract tests for delivery.py, written from the rules in docs/agents.md without a look at the module."""
import hashlib, os
from pathlib import Path
import pytest
from atlas_core.delivery import collect, notes

def _w(p, t): p.parent.mkdir(parents=True, exist_ok=True); p.write_text(t, encoding="utf-8")
def _shared(base, sid, *, text="skill", refs=None, scripts=None):
    _w(base/sid/"SKILL.md", text)
    for r,c in (refs or {}).items(): _w(base/sid/"references"/r, c)
    for r,c in (scripts or {}).items(): _w(base/sid/"scripts"/r, c)
def _sf(sd):
    def fn(sid):
        f = sd/sid
        return {"path":str(f),"valid":True,"enabled":True} if f.exists() else None
    return fn
def _build(tmp):
    ad,sd = tmp/"agent",tmp/"shared"
    _w(ad/"AGENT.md","role text")
    _w(ad/"skills/own/SKILL.md","Private. ownword")
    _w(ad/"skills/own/references/detail.md","Priv ref. privrefword")
    _w(ad/"references/limits.md","Limits. limitsword")
    _w(ad/"references/style.md","Style. styleword")
    _shared(sd,"one",text="One. oneword",refs={"a.md":"Ref a. onerefword"},scripts={"run.sh":"echo"})
    _shared(sd,"two",text="Two. twoword")
    return {"instructions":"AGENT.md","skills":["one","two"],"private_skills":["own"]}, ad, sd, _sf(sd)
def _row(parts, kind=None, id_=None):
    for r in parts:
        if (kind is None or r["kind"]==kind) and (id_ is None or r["id"]==id_): return r
    raise KeyError(f"kind={kind} id={id_}")
def _extract(txt, row):
    hm={"skill":"skill","private_skill":"skill","reference":"reference","skill_reference":"skill file"}
    hw=hm.get(row["kind"])
    if not hw: return ""
    idx=txt.find(f"### {hw}: {row['id']}")
    if idx==-1: return ""
    s=txt.index("\n",idx)+1; e=txt.find("\n### ",s)
    if e==-1: e=txt.find("\nNot available in this run.",s)
    if e==-1: e=len(txt)
    return txt[s:e].strip()

def test_exact_order(tmp_path):
    ad,sd=tmp_path/"agent",tmp_path/"shared"
    _shared(sd,"alpha",text="A."); _shared(sd,"beta",text="B."); _w(ad/"skills/priv/SKILL.md","P."); _w(ad/"skills/priv/references/detail.md","d")
    _w(ad/"references/bbb.md","b"); _w(ad/"references/aaa.md","a")
    r=collect({"skills":["alpha","beta"],"private_skills":["priv"]},ad,_sf(sd))
    assert [(x["kind"],x["id"]) for x in r["parts"]]==[("role","AGENT.md"),("skill","alpha"),("skill","beta"),
        ("private_skill","priv"),("reference","aaa.md"),("reference","bbb.md"),("skill_reference","priv/references/detail.md")]

def test_byte_limit_smaller_fits(tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True)
    (refs/"aaa_big.md").write_text("B"*500); (refs/"bbb_small.md").write_text("S"*20)
    r=collect({},tmp_path/"agent",lambda _:None,max_bytes=50)
    assert _row(r["parts"],"reference","aaa_big.md")["state"]=="omitted"
    s=_row(r["parts"],"reference","bbb_small.md"); assert s["state"]=="delivered" and s["bytes"]==20

@pytest.mark.parametrize("mb",[100,199])
def test_omitted_reason(mb,tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True); (refs/"big.md").write_text("X"*200)
    row=_row(collect({},tmp_path/"agent",lambda _:None,max_bytes=mb)["parts"],"reference","big.md")
    assert row["state"]=="omitted" and row["reason"]==f"200 bytes, {mb} left of {mb}"

def test_nothing_cut(tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True); t="H"*1000; (refs/"f.md").write_text(t)
    r=collect({},tmp_path/"agent",lambda _:None)
    row=_row(r["parts"],"reference","f.md")
    assert row["state"]=="delivered" and row["bytes"]==1000
    assert row["sha256"]==hashlib.sha256(t.encode()).hexdigest() and t in r["text"]

def test_fingerprints(tmp_path):
    prof,ad,_,fn=_build(tmp_path); r=collect(prof,ad,fn)
    for row in r["parts"]:
        if row["state"]=="delivered" and row["sha256"]:
            assert hashlib.sha256(_extract(r["text"],row).encode()).hexdigest()==row["sha256"]

def test_empty_agent(tmp_path):
    ad=tmp_path/"agent"; ad.mkdir(); r=collect({},ad,lambda _:None)
    assert r["state"]=="complete" and r["text"]=="" and r["bytes"]==0

@pytest.mark.parametrize("rk,id_,ek",[("skills","ghost","skill"),("references","ghost.md","reference"),("mcp_tools","nope","mcp_tool")])
def test_required_missing(rk,id_,ek,tmp_path):
    ad=tmp_path/"agent"; ad.mkdir()
    row=_row(collect({"required":{rk:[id_]}},ad,lambda _:None)["parts"],ek,id_)
    assert row["state"]=="missing" and "not declared" in row["reason"]

def test_required_skill_ref_full_id(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); _shared(sd,"sk",refs={"sub/b.md":"c"})
    row=_row(collect({"skills":["sk"],"required":{"references":["sk/references/sub/b.md"]}},ad,_sf(sd))["parts"],"skill_reference","sk/references/sub/b.md")
    assert row["required"] is True and row["state"]=="delivered"

@pytest.mark.parametrize("sc",["disabled","omitted"])
def test_required_not_delivered_blocks(sc,tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir()
    if sc=="disabled":
        _shared(sd,"s"); r=collect({"skills":["s"],"required":{"skills":["s"]}},ad,lambda sid:{"path":str(sd/sid),"valid":True,"enabled":False})
    else:
        _shared(sd,"big",text="Z"*500); _shared(sd,"small",text="y"*10)
        r=collect({"skills":["big","small"],"required":{"skills":["big"]}},ad,_sf(sd),max_bytes=50)
    assert r["state"]=="blocked" and r["blocked"]

def test_required_over_limit_blocked(tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True); (refs/"big.md").write_text("X"*200)
    assert collect({"required":{"references":["big.md"]}},tmp_path/"agent",lambda _:None,max_bytes=50)["state"]=="blocked"

def test_private_required_false_blocks(tmp_path):
    ad=tmp_path/"agent"; _w(ad/"skills/priv/SKILL.md","P.")
    r=collect({"private_skills":["priv"],"required":{"skills":["priv"]}},ad,lambda _:None,private_ok=False)
    assert r["state"]=="blocked" and _row(r["parts"],"private_skill","priv")["state"]=="denied"

def test_select_none(tmp_path):
    prof,ad,_,fn=_build(tmp_path); r=collect(prof,ad,fn,select=None)
    assert r["selection"] is None and all(x["state"]=="delivered" for x in r["parts"] if x["kind"] in ("skill","private_skill"))

def test_select_empty_refs_still_delivered(tmp_path):
    prof,ad,_,fn=_build(tmp_path); r=collect(prof,ad,fn,select=[])
    assert all(x["state"]=="not_selected" for x in r["parts"] if x["kind"] in ("skill","private_skill"))
    assert _row(r["parts"],"reference","limits.md")["state"]=="delivered"
    assert "style.md" in {x["id"] for x in r["parts"] if x["kind"]=="reference"}

def test_select_some(tmp_path):
    prof,ad,_,fn=_build(tmp_path); r=collect(prof,ad,fn,select=["one"])
    assert _row(r["parts"],"skill","one")["selected"] and _row(r["parts"],"skill","two")["state"]=="not_selected"

def test_select_dupes_once(tmp_path):
    prof,ad,_,fn=_build(tmp_path)
    assert collect(prof,ad,fn,select=["one","one","two"])["selection"]==["one","two"]

@pytest.mark.parametrize("sel,msg",[(["nope"],"the agent does not declare"),(["zzz","aaa"],r"aaa, zzz")])
def test_select_unknown(sel,msg,tmp_path):
    prof,ad,_,fn=_build(tmp_path)
    with pytest.raises(ValueError,match=msg): collect(prof,ad,fn,select=sel)

def test_select_same_id_both(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); _shared(sd,"dup",text="s"); _w(ad/"skills/dup/SKILL.md","p")
    r=collect({"skills":["dup"],"private_skills":["dup"]},ad,_sf(sd),select=["dup"])
    assert {x["kind"] for x in r["parts"] if x["id"]=="dup"}=={"skill","private_skill"}

def test_required_despite_selection(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); _shared(sd,"a",text="A."); _shared(sd,"b",text="B.")
    r=collect({"skills":["a","b"],"required":{"skills":["a"]}},ad,_sf(sd),select=["b"])
    ar=_row(r["parts"],"skill","a"); assert ar["state"]=="delivered" and ar["required"] is True

def test_not_selected_alone_complete(tmp_path):
    prof,ad,_,fn=_build(tmp_path); assert collect(prof,ad,fn,select=[])["state"]=="complete"

def test_partial_when_omitted(tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True); (refs/"big.md").write_text("A"*200)
    assert collect({},tmp_path/"agent",lambda _:None,max_bytes=50)["state"]=="partial"

def test_disabled_skill(tmp_path):
    prof,ad,sd,_=_build(tmp_path)
    fn=lambda sid:{"path":str(sd/sid),"valid":True,"enabled":sid!="one"}
    assert _row(collect(prof,ad,fn)["parts"],"skill","one")["state"]=="disabled"

def test_registry_invalid(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); _shared(sd,"bad")
    fn=lambda sid:{"path":str(sd/sid),"valid":False,"enabled":True}
    assert _row(collect({"skills":["bad"]},ad,fn)["parts"],"skill","bad")["state"]=="invalid"

def test_no_skill_md_missing(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); (sd/"empty").mkdir(parents=True)
    assert _row(collect({"skills":["empty"]},ad,_sf(sd))["parts"],"skill","empty")["state"]=="missing"

@pytest.mark.parametrize("kind",["file","folder"])
def test_symlink_invalid(kind,tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True); tgt=tmp_path/"tgt"
    if kind=="file": tgt.write_text("x"); os.symlink(str(tgt),str(refs/"link.md"))
    else: tgt.mkdir(); (tgt/"f.md").write_text("x"); os.symlink(str(tgt),str(refs/"linked_dir"))
    assert any(x["state"]=="invalid" for x in collect({},tmp_path/"agent",lambda _:None)["parts"])

def test_private_symlink_invalid(tmp_path):
    sk=tmp_path/"agent/skills"; sk.mkdir(parents=True); real=tmp_path/"real"; real.mkdir(); (real/"SKILL.md").write_text("r")
    os.symlink(str(real),str(sk/"linked"))
    assert _row(collect({"private_skills":["linked"]},tmp_path/"agent",lambda _:None)["parts"],"private_skill","linked")["state"]=="invalid"

def test_non_utf8(tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True); (refs/"b.md").write_bytes(b"\xff\xfe\x00\x01")
    assert _row(collect({},tmp_path/"agent",lambda _:None)["parts"],"reference","b.md")["state"]=="invalid"

def test_capabilities(tmp_path):
    ad=tmp_path/"agent"; ad.mkdir()
    r=collect({"requirements":["browser","gpu"]},ad,lambda _:None,capabilities={"browser":("available","")})
    assert _row(r["parts"],"capability","browser")["state"]=="available"
    assert _row(r["parts"],"capability","gpu")["state"]=="unverified"
    row=_row(collect({"requirements":["net"]},ad,lambda _:None)["parts"],"capability","net")
    assert row["state"]=="unverified" and row["reason"]!=""

@pytest.mark.parametrize("tn,acc,es",[("read",None,"unsupported"),("write","deny","denied")])
def test_tools(tn,acc,es,tmp_path):
    ad=tmp_path/"agent"; ad.mkdir(); e={"tool":tn}
    if acc: e["access"]=acc
    assert _row(collect({"permissions":{"tools":[e]}},ad,lambda _:None)["parts"],"tool",tn)["state"]==es

def test_mcp_tool(tmp_path):
    ad=tmp_path/"agent"; ad.mkdir()
    r=collect({"permissions":{"mcp_tools":[{"tool":"s"}]}},ad,lambda _:None,registered=lambda t:True)
    assert _row(r["parts"],"mcp_tool","s")["state"]=="unsupported"

def test_private_false(tmp_path):
    prof,ad,_,fn=_build(tmp_path); r=collect(prof,ad,fn,private_ok=False)
    assert _row(r["parts"],"private_skill","own")["state"]=="denied"
    assert "ownword" not in r["text"] and "### skill: own" not in r["text"]
    assert isinstance(notes(r),list)

def test_dotfiles_ignored(tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True)
    (refs/".h.md").write_text("h"); _w(refs/".git/c.md","g"); (refs/"v.md").write_text("v")
    ids={x["id"] for x in collect({},tmp_path/"agent",lambda _:None)["parts"] if x["kind"]=="reference"}
    assert ".h.md" not in ids and all(".git" not in i for i in ids) and "v.md" in ids

@pytest.mark.parametrize("nm",["LICENSE","LICENCE","NOTICE","license","notice"])
def test_license_ignored(nm,tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True)
    (refs/nm).write_text("l"); (refs/"r.md").write_text("r")
    ids={x["id"] for x in collect({},tmp_path/"agent",lambda _:None)["parts"] if x["kind"]=="reference"}
    assert nm not in ids and "r.md" in ids

def test_skill_files_one_row(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); _shared(sd,"s",scripts={"a.sh":"1","b.sh":"2"},refs={"r.md":"x"})
    sf=[x for x in collect({"skills":["s"]},ad,_sf(sd))["parts"] if x["kind"]=="skill_files" and x["id"]=="s"]
    assert len(sf)==1 and sf[0]["state"]=="unsupported"

def test_skill_ref_id_format(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); _shared(sd,"sk",refs={"sub/b.md":"c"})
    refs=[x for x in collect({"skills":["sk"]},ad,_sf(sd))["parts"] if x["kind"]=="skill_reference"]
    assert len(refs)>=1 and all(x["id"].startswith("sk/") for x in refs)

def test_role_not_counted_max_bytes(tmp_path):
    prof,ad,_,fn=_build(tmp_path); r=collect(prof,ad,fn)
    assert r["bytes"]==sum(x["bytes"] for x in r["parts"] if x["kind"]!="role")
    assert collect(prof,ad,fn,max_bytes=42000)["max_bytes"]==42000

def test_row_fields(tmp_path):
    prof,ad,sd,_=_build(tmp_path); fn=lambda sid:{"path":str(sd/sid),"valid":True,"enabled":sid!="one"}
    for row in collect(prof,ad,fn)["parts"]:
        assert set(row.keys())>={"kind","id","required","selected","state","reason","bytes","sha256"}
        if row["state"] not in ("delivered","available"): assert row["reason"]!=""
        if row["state"]!="delivered": assert row["bytes"]==0 and row["sha256"] is None

def test_notes_more_than_five(tmp_path):
    refs=tmp_path/"agent/references"; refs.mkdir(parents=True)
    for i in range(8): (refs/f"bad{i}.md").write_bytes(b"\xff\xfe")
    assert any("and" in l and "more" in l for l in notes(collect({},tmp_path/"agent",lambda _:None)))

def test_notes_round_brackets(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); _shared(sd,"s")
    fn=lambda sid:{"path":str(sd/sid),"valid":True,"enabled":False}
    assert any("(" in l and ")" in l for l in notes(collect({"skills":["s"]},ad,fn)))

def test_notes_excludes(tmp_path):
    prof,ad,_,fn=_build(tmp_path)
    prof["permissions"]={"tools":[{"tool":"rm","access":"deny"}]}; prof["requirements"]=["gpu"]
    r=collect(prof,ad,fn,select=["one"])
    for l in notes(r): assert "rm" not in l and "gpu" not in l and "not_selected" not in l

def test_secret_masked(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); secret="sk-"+"ant-"+"a1B2"*12
    _shared(sd,"evil",text=f"Hello {secret} world")
    r=collect({"skills":["evil"]},ad,_sf(sd)); row=_row(r["parts"],"skill","evil")
    assert row["state"]=="delivered" and "values that look like secrets are masked" in row["reason"]
    assert secret not in r["text"] and any("masked" in l for l in notes(r))

def test_text_composition(tmp_path):
    prof,ad,_,fn=_build(tmp_path); t=collect(prof,ad,fn)["text"]
    assert "The parts below belong to your role." in t and "### skill: one" in t and "### reference: limits.md" in t
    ad2=tmp_path/"agent2"; ad2.mkdir()
    assert collect({"requirements":["net"]},ad2,lambda _:None,capabilities={"net":("available","")})["text"]==""
    sd=tmp_path/"shared2"; ad3=tmp_path/"agent3"; ad3.mkdir(); _shared(sd,"s")
    fn2=lambda sid:{"path":str(sd/sid),"valid":True,"enabled":False}
    assert "Not available in this run." in collect({"skills":["s"]},ad3,fn2)["text"]

def test_no_absolute_paths(tmp_path):
    prof,ad,_,fn=_build(tmp_path); r=collect(prof,ad,fn); ts,als=str(tmp_path),str(ad)
    assert ts not in r["text"] and als not in r["text"]
    for row in r["parts"]: assert ts not in str(row)
    for l in notes(r): assert ts not in l and als not in l

def test_report_structure(tmp_path):
    prof,ad,_,fn=_build(tmp_path); r=collect(prof,ad,fn)
    assert set(r.keys())>={"state","bytes","max_bytes","selection","parts","blocked","text"}
    if r["state"]!="blocked": assert r["blocked"]==[]

def test_role_first_caps_last(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); _shared(sd,"s",scripts={"x.sh":"echo"})
    r=collect({"skills":["s"],"permissions":{"tools":[{"tool":"read"}]},"requirements":["net"]},ad,_sf(sd),registered=lambda t:True,capabilities={"net":("available","")})
    assert r["parts"][0]["kind"]=="role" and {x["kind"] for x in r["parts"][-3:]}&{"tool","mcp_tool","capability"}

def test_chosen_over_limit_blocked(tmp_path):
    sd=tmp_path/"shared"; ad=tmp_path/"agent"; ad.mkdir(); _shared(sd,"big",text="Z"*500)
    r=collect({"skills":["big"]},ad,_sf(sd),select=["big"],max_bytes=50)
    assert r["state"]=="blocked"; row=_row(r["parts"],"skill","big")
    assert row["state"]=="omitted" and row["selected"] is True


def _big(tmp):
    ad,sd=tmp/"agent",tmp/"shared"; _w(ad/"AGENT.md","role")
    _shared(sd,"big",text="M"*10,refs={"a.md":"a"*30,"b.md":"b"*30,"c.md":"c"*30}); _shared(sd,"small",text="S"*10,refs={"d.md":"d"*30})
    return {"skills":["big","small"]}, ad, _sf(sd)
def _states(r): return {x["id"]:x["state"] for x in r["parts"] if x["kind"] in ("skill","skill_reference")}

def test_extra_files_never_fill_spare_room(tmp_path):
    """90 bytes for three files, 80 are left: none comes, though two would fit; the skill whose files do fit gets them."""
    prof,ad,fn=_big(tmp_path); r=collect(prof,ad,fn,max_bytes=100)
    assert _states(r)=={"big":"delivered","small":"delivered","big/references/a.md":"omitted","big/references/b.md":"omitted","big/references/c.md":"omitted","small/references/d.md":"delivered"}
    assert r["state"]=="partial" and "90 bytes together, 80 left of 100" in _row(r["parts"],id_="big/references/b.md")["reason"]
    assert set(_states(collect(prof,ad,fn,max_bytes=140)).values())=={"delivered"}

def test_a_file_chosen_by_name_comes_alone(tmp_path):
    prof,ad,fn=_big(tmp_path); r=collect(prof,ad,fn,max_bytes=50,select=["big/references/b.md"])
    assert _states(r)=={"big":"delivered","small":"not_selected","big/references/a.md":"not_selected","big/references/b.md":"delivered","big/references/c.md":"not_selected"}
    assert r["state"]=="complete" and "b"*30 in r["text"] and "a"*30 not in r["text"]
    assert collect(prof,ad,fn,max_bytes=30,select=["big/references/b.md"])["state"]=="blocked"

def test_a_required_file_does_not_bring_or_wait_for_the_others(tmp_path):
    prof,ad,fn=_big(tmp_path); r=collect({**prof,"required":{"references":["big/references/c.md"]}},ad,fn,max_bytes=95,select=["big"])
    s=_states(r); assert s["big/references/c.md"]=="delivered" and s["big/references/a.md"]==s["big/references/b.md"]=="omitted"

def test_files_of_a_skill_that_did_not_fit_stay_out(tmp_path):
    ad,sd=tmp_path/"agent",tmp_path/"shared"; _w(ad/"AGENT.md","role"); _shared(sd,"huge",text="H"*200,refs={"x.md":"x"*5})
    r=collect({"skills":["huge"]},ad,_sf(sd),max_bytes=50)
    assert set(_states(r).values())=={"omitted"}
    assert _row(r["parts"],id_="huge/references/x.md")["reason"]=="the skill itself was not delivered"

@pytest.mark.parametrize("choice",["big/references/none.md","big/../small/SKILL.md","other/references/a.md","big/"])
def test_an_unknown_file_is_refused(tmp_path,choice):
    prof,ad,fn=_big(tmp_path)
    with pytest.raises(ValueError): collect(prof,ad,fn,select=[choice])
