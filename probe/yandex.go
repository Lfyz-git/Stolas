package main

import (
 "context"
 "encoding/json"
 "fmt"
 "io"
 "net/http"
 "net/url"
 "regexp"
 "strconv"
 "strings"
)

const yandexDiscovery = "https://yandex.ru/internet/api/v0/get-probes"

type endpoint struct {
 URL string `json:"url"`
 Size int64 `json:"size"`
 PostURL string `json:"postUrl"`
 StatsURL string `json:"statsUrl"`
}
type discoveryResponse struct {
 Download struct { Probes []endpoint `json:"probes"` } `json:"download"`
 Upload struct { Probes []endpoint `json:"probes"` } `json:"upload"`
}

func validHTTPS(raw string) bool {
 u,err:=url.Parse(raw)
 return err==nil && u.Scheme=="https" && u.Hostname()!="" && u.User==nil
}

var fileSizeHint=regexp.MustCompile("(?i)([0-9]+)(kb|mb|gb)")
func downloadSize(p endpoint) int64 {
 if p.Size>0 {return p.Size}
 m:=fileSizeHint.FindStringSubmatch(p.URL)
 if len(m)!=3 {return 0}
 n,err:=strconv.ParseInt(m[1],10,32)
 if err!=nil {return 0}
 switch strings.ToLower(m[2]) {
 case "kb":return n*1024
 case "mb":return n*1024*1024
 case "gb":return n*1024*1024*1024
 }
 return 0
}

func selectYandexDownload(d discoveryResponse)(string,error){
 var selected endpoint
 for _,p:=range d.Download.Probes {
  if validYandexCDN(p.URL) && (selected.URL=="" || downloadSize(p)>downloadSize(selected)) {selected=p}
 }
 if selected.URL=="" {return "",fmt.Errorf("Yandex discovery returned no supported download endpoint")}
 return selected.URL,nil
}

func validYandexCDN(raw string) bool {
 if !validHTTPS(raw) {return false}
 u,_:=url.Parse(raw)
 return strings.HasSuffix(strings.ToLower(u.Hostname()),".cdn.yandex.net") && (u.Port()=="" || u.Port()=="443")
}

type uploadPair struct {
 post string
 stats string
 host string
}

func selectYandexUploads(d discoveryResponse, limit int) []uploadPair {
 var pairs []uploadPair
 seen:=map[string]bool{}
 for _,p:=range d.Upload.Probes {
  if !validYandexCDN(p.PostURL)||!validYandexCDN(p.StatsURL) {continue}
  post,_:=url.Parse(p.PostURL)
  stats,_:=url.Parse(p.StatsURL)
  pq,sq:=post.Query(),stats.Query()
  if post.Host!=stats.Host || post.Path!=stats.Path || !strings.HasSuffix(post.Path,"/upload-http") ||
   pq.Get("type")!="upload" || sq.Get("type")!="stats" ||
   pq.Get("sid")=="" || pq.Get("sid")!=sq.Get("sid") ||
   pq.Get("mid")=="" || pq.Get("mid")!=sq.Get("mid") {continue}
  key:=post.Host+"|"+pq.Get("mid")+"|"+pq.Get("sid")
  if seen[key] {continue}
  seen[key]=true
  pairs=append(pairs,uploadPair{post:p.PostURL,stats:p.StatsURL,host:post.Hostname()})
 }
 // Prefer distinct CDN hosts before allocating additional sessions on them.
 ordered:=make([]uploadPair,0,len(pairs))
 hosts:=map[string]bool{}
 for _,p:=range pairs {if !hosts[p.host] {hosts[p.host]=true;ordered=append(ordered,p)}}
 used:=map[string]bool{}
 for _,p:=range ordered {used[p.post]=true}
 for _,p:=range pairs {if !used[p.post] {ordered=append(ordered,p)}}
 if len(ordered)>limit {ordered=ordered[:limit]}
 return ordered
}

func discoverYandex(ctx context.Context,c *http.Client)(discoveryResponse,error){
 var d discoveryResponse
 req,err:=http.NewRequestWithContext(ctx,http.MethodGet,yandexDiscovery,nil)
 if err!=nil {return d,err}
 req.Header.Set("Accept","application/json")
 resp,err:=c.Do(req)
 if err!=nil {return d,fmt.Errorf("Yandex discovery: %w",err)}
 defer resp.Body.Close()
 if resp.StatusCode!=http.StatusOK {return d,fmt.Errorf("Yandex discovery HTTP %d",resp.StatusCode)}
 if err=json.NewDecoder(io.LimitReader(resp.Body,1<<20)).Decode(&d);err!=nil {return d,fmt.Errorf("Yandex discovery JSON: %w",err)}
 return d,nil
}
