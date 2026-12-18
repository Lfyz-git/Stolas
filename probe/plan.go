package main

import (
 "context"
 "encoding/json"
 "errors"
 "fmt"
 "io"
 "net"
 "net/url"
 "os"
 "time"
)

// Preparation transfers no speed-test payload. The Core checks every resolved
// destination before invoking execution; these IPs are pinned for that run.
type measurementPlan struct {
 Provider string `json:"provider"`
 Direction string `json:"direction"`
 Target string `json:"target,omitempty"`
 Uploads []planPair `json:"uploads,omitempty"`
 Addresses map[string]string `json:"addresses"`
 Port int `json:"port,omitempty"`
}

type planPair struct {
 Post string `json:"post"`
 Stats string `json:"stats"`
}

func (p measurementPlan) hosts(n int) (map[string]bool, []uploadPair, error) {
 hosts:=map[string]bool{}
 var pairs []uploadPair
 if p.Direction!="download" && p.Direction!="upload" {return nil,nil,errors.New("invalid direction")}
 add:=func(raw string) bool {
  if !validHTTPS(raw) {return false}
  u,_:=url.Parse(raw)
  hosts[u.Hostname()]=true
  return true
 }
 switch p.Provider {
 case "yandex":
  if p.Direction=="download" {
   if len(p.Uploads)!=0 || !validYandexCDN(p.Target) || !add(p.Target) {return nil,nil,errors.New("invalid download plan")}
  } else {
   if p.Target!="" || len(p.Uploads)==0 || len(p.Uploads)>n {return nil,nil,errors.New("invalid upload plan")}
   var d discoveryResponse
   for _,pair:=range p.Uploads {
    d.Upload.Probes=append(d.Upload.Probes,endpoint{PostURL:pair.Post,StatsURL:pair.Stats})
   }
   pairs=selectYandexUploads(d,n)
   if len(pairs)!=len(p.Uploads) {return nil,nil,errors.New("invalid upload endpoint pairs")}
   for _,pair:=range pairs {hosts[pair.host]=true}
  }
 case "selectel":
  if p.Direction!="download" || len(p.Uploads)!=0 || p.Target!="https://speedtest.selectel.ru/1GB" || !add(p.Target) {return nil,nil,errors.New("invalid Selectel plan")}
 case "iperf3":
  if len(p.Uploads)!=0 || p.Target=="" || p.Target[0]=='-' || p.Port<1 || p.Port>65535 {return nil,nil,errors.New("invalid iperf3 plan")}
  hosts[p.Target]=true
 default:
  return nil,nil,errors.New("invalid provider")
 }
 return hosts,pairs,nil
}

func (p measurementPlan) validate(n int)([]uploadPair,error) {
 hosts,pairs,err:=p.hosts(n)
 if err!=nil {return nil,err}
 if len(hosts)!=len(p.Addresses) {return nil,errors.New("unexpected addresses in plan")}
 for host:=range hosts {
  ip:=net.ParseIP(p.Addresses[host])
  if ip==nil || ip.To4()==nil || ip.IsUnspecified() || ip.IsMulticast() {return nil,errors.New("invalid IPv4 address in plan")}
 }
 return pairs,nil
}

func preparePlan(ctx context.Context,provider,direction,target,host string,port,n int,bind string,timeout time.Duration)(measurementPlan,error) {
 p:=measurementPlan{Provider:provider,Direction:direction,Addresses:map[string]string{}}
 switch provider {
 case "yandex":
  if target!="" {return p,errors.New("Yandex endpoint must be discovered")}
  c:=pinnedHTTPClient(n,nil,bind,timeout)
  defer c.CloseIdleConnections()
  d,err:=discoverYandex(ctx,c)
  if err!=nil {return p,err}
  if direction=="download" {
   p.Target,err=selectYandexDownload(d)
   if err!=nil {return p,err}
  } else {
   for _,pair:=range selectYandexUploads(d,n) {p.Uploads=append(p.Uploads,planPair{Post:pair.post,Stats:pair.stats})}
  }
 case "selectel":
  if target!="" && target!="https://speedtest.selectel.ru/1GB" {return p,errors.New("unsupported Selectel plan URL")}
  p.Target="https://speedtest.selectel.ru/1GB"
 case "iperf3":
  p.Target=host
  p.Port=port
 }
 hosts,_,err:=p.hosts(n)
 if err!=nil {return p,err}
 for host:=range hosts {
  addresses,err:=net.DefaultResolver.LookupIP(ctx,"ip4",host)
  if err!=nil || len(addresses)==0 {return p,errors.New("endpoint IPv4 resolution failed")}
  p.Addresses[host]=addresses[0].String()
 }
 _,err=p.validate(n)
 return p,err
}

func executePlan(ctx context.Context,p measurementPlan,n int,duration time.Duration,bind string,timeout time.Duration)(result,error) {
 pairs,err:=p.validate(n)
 if err!=nil {return result{},err}
 if p.Provider=="iperf3" {
  if duration%time.Second!=0 {return result{},errors.New("invalid iperf3 duration")}
  return measureIperfBound(ctx,p.Addresses[p.Target],p.Port,p.Direction,n,duration,bind,timeout),nil
 }
 if p.Provider=="yandex" && p.Direction=="upload" {
  return measureYandexUploadWithClients(ctx,pairs,duration,p.Addresses,bind,timeout),nil
 }
 client:=pinnedHTTPClient(n,p.Addresses,bind,timeout)
 defer client.CloseIdleConnections()
 return measureHTTP(ctx,client,p.Provider,p.Target,p.Direction,0,n,duration),nil
}

func runPlan(ctx context.Context,prepare bool,provider,direction,target,host string,port,n int,duration time.Duration,bind string,timeout time.Duration) int {
 if prepare {
  prepCtx,cancel:=context.WithTimeout(ctx,15*time.Second)
  defer cancel()
  p,err:=preparePlan(prepCtx,provider,direction,target,host,port,n,bind,timeout)
  if err!=nil {fmt.Fprintln(os.Stderr,"measurement preparation failed");return 1}
  if json.NewEncoder(os.Stdout).Encode(p)!=nil {return 1}
  return 0
 }
 var p measurementPlan
 decoder:=json.NewDecoder(io.LimitReader(os.Stdin,1<<20))
 decoder.DisallowUnknownFields()
 if decoder.Decode(&p)!=nil || p.Provider!=provider || p.Direction!=direction {fmt.Fprintln(os.Stderr,"invalid measurement plan");return 2}
 var trailing any
 if decoder.Decode(&trailing)!=io.EOF {fmt.Fprintln(os.Stderr,"unexpected measurement plan data");return 2}
 out,err:=executePlan(ctx,p,n,duration,bind,timeout)
 if err!=nil {fmt.Fprintln(os.Stderr,"invalid measurement plan");return 2}
 if json.NewEncoder(os.Stdout).Encode(out)!=nil || out.Status!="ok" {return 1}
 return 0
}
