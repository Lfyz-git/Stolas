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

func selectYandex(d discoveryResponse,direction string)(string,int64,error){
 if direction=="download" {
  var selected endpoint
  for _,p:=range d.Download.Probes {
   if validHTTPS(p.URL) && (selected.URL=="" || downloadSize(p)>downloadSize(selected)) {selected=p}
  }
  if selected.URL!="" {return selected.URL,0,nil}
 } else if direction=="upload" {
  for _,p:=range d.Upload.Probes {
   if !validHTTPS(p.URL) {continue}
   size:=p.Size
   if size==0 {size=8<<20}
   if size>=64<<10 && size<=64<<20 {return p.URL,size,nil}
  }
 }
 return "",0,fmt.Errorf("Yandex discovery returned no supported %s endpoint",direction)
}

func discoverYandex(ctx context.Context,c *http.Client,direction string)(string,int64,error){
 req,err:=http.NewRequestWithContext(ctx,http.MethodGet,yandexDiscovery,nil)
 if err!=nil {return "",0,err}
 req.Header.Set("Accept","application/json")
 resp,err:=c.Do(req)
 if err!=nil {return "",0,fmt.Errorf("Yandex discovery: %w",err)}
 defer resp.Body.Close()
 if resp.StatusCode!=http.StatusOK {return "",0,fmt.Errorf("Yandex discovery HTTP %d",resp.StatusCode)}
 var d discoveryResponse
 if err=json.NewDecoder(io.LimitReader(resp.Body,1<<20)).Decode(&d);err!=nil {return "",0,fmt.Errorf("Yandex discovery JSON: %w",err)}
 return selectYandex(d,direction)
}
